"""Dial contracts using real sessions, contact leases and deterministic I/O."""

from __future__ import annotations

from custom_components.voip_stack.pbx.dial.pickup_fork import run_pickup_fork

from custom_components.voip_stack.drivers.ws.dial import BrowserLeg as DocumentOfferPayload, DocumentOffers

from custom_components.voip_stack.pbx.call.pending_route import PendingRoute

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.drivers.ws.participants import bind_document_controller


import asyncio
from dataclasses import dataclass, replace

import pytest

from tests.support.module_loader import load_voip_stack_module


registry_module = load_voip_stack_module('pbx.runtime.registry')
contacts_module = load_voip_stack_module("pbx.account.browser_documents")
offers_module = load_voip_stack_module("drivers.sip.outbound_attempts")
dial_module = load_voip_stack_module("pbx.dial.dial_fork")
attempt_module = load_voip_stack_module("pbx.dial.dial_attempt")
selection_module = load_voip_stack_module("pbx.plan.routing")
route_selection = load_voip_stack_module("pbx.call.route_selection")
transactions = load_voip_stack_module("core.transactions")


@dataclass
class PreparedPort:
    registry: object
    session: object
    payload: object
    committed: bool = False
    retired: bool = False

    def commit(self):
        if self.retired:
            raise RuntimeError("The prepared port was withdrawn")
        self.registry.add_leg(self.session.call_id, self.payload.candidate_id,
            kind=LegKind.SIP, role="callee", endpoint_id=self.payload.endpoint_id, state="in_call")
        transactions.preserve(self, "committed")
        self.committed = True
        return self.session.legs[self.payload.candidate_id]

    async def rollback(self):
        if not self.committed:
            self.retired = True


@dataclass
class OfferedPhone:
    candidate_id: str
    endpoint_id: str


@dataclass
class ApplicationOwner:
    session: object


class DialFixture:
    """One coherent fake protocol boundary around the real call owner."""

    def __init__(self, *, acceptance_limit=1, clock=None):
        self.registry = registry_module.CallRegistry(allow_dark_sessions=True, clock=clock)
        self.session = self.registry.upsert("conversation", state="ringing", owner="router")
        self.contacts = contacts_module.BrowserDocuments()
        self.ready = {}
        self.prepared = {}
        self.closed = []
        self.started = {}
        self.dial = attempt_module.DialAttempt(self.session,
            acceptance_limit=acceptance_limit,
            offers=DocumentOffers(current=lambda leg: self.contacts.is_current(leg.presence_record), prepare=self.prepare_browser),
            )

    def document(self, identity, *, account="account", user="owner"):
        contact = self.contacts.acquire(account, identity, object(), user)
        payload = DocumentOfferPayload(account, account, account, "device",
            media_client_id=identity, presence_token=contact.token, presence_record=contact)
        self.ready[identity] = asyncio.Event()
        self.started[identity] = asyncio.Event()
        return payload, self.dial.offers.candidate(payload)

    async def prepare_browser(self, payload, _choice):
        self.started[payload.media_client_id].set()
        await self.ready[payload.media_client_id].wait()
        prepared = PreparedPort(self.registry, self.session, payload)
        self.prepared[payload.candidate_id] = prepared
        return prepared

    def respond(self, payload, *, action="answer_ha", reason=""):
        return self.dial.offers.respond(route_selection.RouteChoice(action=action,
            endpoint_id=payload.endpoint_id, media_client_id=payload.media_client_id,
            decline_reason=reason))

    def phone(self, identity="sip", *, ready=None):
        payload = OfferedPhone(identity, "account")
        async def dial():
            if ready is not None:
                await ready.wait()
            return dial_module.DialOutcome(dial_module.DialDisposition.ANSWERED)
        async def close(_mode):
            self.closed.append(identity)
        return payload, dial_module.DialCandidate(identity, dial, close, endpoint_id=payload.endpoint_id)

    def bind(self, payload, candidate, *, before_commit=None):
        async def commit(value):
            if before_commit is not None:
                await before_commit(value)
            self.dial.operation.require_current()
            prepared = self.prepared.get(value.candidate_id) or PreparedPort(
                self.registry, self.session, value)
            participant = prepared.commit()
            self.dial.adopt(value, participant)
        async def adopt():
            return await self.dial.commit_offer(payload, commit)
        return replace(candidate, adopt=adopt, transferred=lambda: self.dial.owns_adoption(payload))

    async def close(self):
        await self.dial.close()
        self.contacts.close()


@pytest.mark.asyncio
async def test_expired_dial_does_not_adopt_an_answer_during_application_preflight():
    from tests.support.virtual_clock import VirtualClock
    _retained_ring = load_voip_stack_module("ha.composition.routing.ring_group_fork")
    clock = VirtualClock()
    fixture = DialFixture(clock=clock)
    answer, entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    payload, candidate = fixture.phone(ready=answer)
    answered = asyncio.Event()
    original_dial = candidate.dial

    async def observed_answer():
        outcome = await original_dial()
        answered.set()
        return outcome

    candidate = replace(candidate, dial=observed_answer)

    async def preflight():
        entered.set()
        await release.wait()
        return True

    async def adopt(value):
        participant = PreparedPort(fixture.registry, fixture.session, value).commit()
        fixture.dial.adopt(value, participant)

    task = asyncio.create_task(run_pickup_fork(fixture.session,
        [candidate], {candidate.candidate_id: payload}, invite=None,
        commit_winner=lambda *_: True,
        adopt_winner=adopt, overall_timeout=1, before_timeout=preflight))
    try:
        async with asyncio.timeout(1):
            while len(clock.pending) < 2:
                await asyncio.sleep(0)
        clock.advance(1)
        await asyncio.wait_for(entered.wait(), 1)
        assert fixture.closed == []
        answer.set()
        await asyncio.wait_for(answered.wait(), 1)
        release.set()
        result, gate = await asyncio.wait_for(task, 1)
        assert result.winner is None, "Expired offers cannot acquire authority during cold preflight"
        assert result.outcome.disposition is dial_module.DialDisposition.TIMEOUT
        assert not gate.adoptions
        assert fixture.closed == [payload.candidate_id]
        assert fixture.session.control.application is None
        assert not clock.pending
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await fixture.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", ["leg", "grant"])
async def test_application_retirement_cannot_consume_replaced_document_identity(replacement):
    from types import SimpleNamespace
    _retained_executor = load_voip_stack_module("pbx.call.operations")
    application_receipt = load_voip_stack_module("pbx.call.application_receipt")
    endpoint_types = load_voip_stack_module("pbx.account.phone_endpoint")
    endpoints = load_voip_stack_module("pbx.account.endpoint_registry").EndpointRegistry()
    endpoints.register(endpoint_types.PhoneEndpoint("account", "Account",
        kind=endpoint_types.EndpointKind.BROWSER))
    fixture = DialFixture()
    registry, session = fixture.registry, fixture.session
    registry.bind_endpoint_registry(endpoints)
    participant = registry.add_leg(session.call_id, "browser:account", kind=LegKind.BROWSER, role='browser_phone',
        endpoint_id="account", state="ringing")
    participant.media_client_id = "old-document"
    assert registry.claim_endpoint(session.call_id, "account", role="group_candidate")
    old_binding = bind_document_controller(registry, session.call_id,
        leg_id=participant.leg_id, document_id="old-document", user_id="owner")
    payload, _candidate = fixture.document("old-document")
    fixture.dial.offers.legs.append(payload)
    route = asyncio.get_running_loop().create_future()
    fixture.dial.route_future = route
    PendingRoute(future=route).publish(registry, session.call_id)
    control = session.control
    if replacement == "leg":
        registry.remove_leg(session.call_id, participant.leg_id)
        successor = registry.add_leg(session.call_id, participant.leg_id, kind=LegKind.BROWSER, role='browser_phone',
            endpoint_id="account", state="ringing")
    else:
        successor = participant
    successor.media_client_id = "new-document"
    binding = bind_document_controller(registry, session.call_id, leg_id=successor.leg_id,
        document_id="new-document", user_id="owner")
    application = SimpleNamespace(session=session, media=object(), resource_name="test-application",
        contact=SimpleNamespace(id="mailbox"))
    session.add_resource(application.resource_name, application, None)
    session.control.bind_application(application)
    receipt = application_receipt.ApplicationCommitReceipt.capture(session, application, media=application.media)
    phase = successor.phase
    try:
        assert binding.grant is not old_binding.grant
        assert fixture.dial.retire_for_application(receipt, control, application.contact.id)
        assert session.legs[successor.leg_id] is successor
        assert successor.phase is phase, "A retained endpoint label cannot authorize retiring a new leg/grant"
        assert session.controllers.document_grant_for(successor.leg_id) is binding.grant
        assert session.endpoint_claims["account"] == "group_candidate"
        assert endpoints.require("account").active_call_id == session.call_id
        assert receipt.current
        assert route.done()
    finally:
        await fixture.close()
        await registry.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("other_live", [False, True])
@pytest.mark.parametrize("rollback", [False, True])
async def test_application_retirement_releases_only_departed_account_at_commit(other_live, rollback):
    from types import SimpleNamespace
    _retained_executor_245 = load_voip_stack_module("pbx.call.operations")
    application_receipt = load_voip_stack_module("pbx.call.application_receipt")
    session_types = load_voip_stack_module("pbx.call.session")
    endpoint_types = load_voip_stack_module("pbx.account.phone_endpoint")
    endpoints = load_voip_stack_module("pbx.account.endpoint_registry").EndpointRegistry()
    endpoints.register(endpoint_types.PhoneEndpoint("account", "Account",
        kind=endpoint_types.EndpointKind.BROWSER))
    fixture = DialFixture()
    registry, session = fixture.registry, fixture.session
    registry.bind_endpoint_registry(endpoints)
    participant = registry.add_leg(session.call_id, "browser:account", kind=LegKind.BROWSER, role='browser_phone',
        endpoint_id="account", state="ringing")
    assert registry.claim_endpoint(session.call_id, "account", role="group_candidate")
    fixture.document("offered-document")
    other = (registry.add_leg(session.call_id, "retained-contact", kind=LegKind.SIP, role="callee",
        endpoint_id="account", state="in_call") if other_live else None)
    route = asyncio.get_running_loop().create_future()
    fixture.dial.route_future = route
    PendingRoute(future=route).publish(registry, session.call_id)
    control, old_phase = session.control, participant.phase
    application = SimpleNamespace(session=session, media=object(), resource_name="test-application",
        contact=SimpleNamespace(id="mailbox"))
    session.add_resource(application.resource_name, application, None)
    session.control.bind_application(application)
    receipt = application_receipt.ApplicationCommitReceipt.capture(session, application, media=application.media)

    def retire():
        with session_types.SessionHandoff(registry, session):
            assert fixture.dial.retire_for_application(receipt, control, application.contact.id)
            assert participant.phase is attempt_module.LegPhase.CLOSING
            assert bool(session.endpoint_claims.get("account")) is other_live
            assert endpoints.require("account").active_call_id == (session.call_id if other_live else "")
            assert not route.done(), "The route must remain pending until the outer publication commits"
            if rollback:
                raise RuntimeError("publication failed")

    try:
        if rollback:
            with pytest.raises(RuntimeError, match="publication failed"):
                retire()
            assert participant.phase is old_phase
            assert session.endpoint_claims["account"] == "group_candidate"
            assert endpoints.require("account").active_call_id == session.call_id
            assert not route.done()
        else:
            retire()
            assert route.done()
        if other is not None:
            assert session.legs[other.leg_id] is other
            assert other.phase is attempt_module.LegPhase.ANSWERED
        assert receipt.current
    finally:
        await fixture.close()
        await registry.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", (0, 1, float("inf")), ids=("immediate", "elapsed", "unbounded"))
async def test_document_admission_deadline_uses_call_clock_and_drains_only_its_offer(timeout):
    from tests.support.virtual_clock import VirtualClock
    clock = VirtualClock()
    fixture = DialFixture(acceptance_limit=None, clock=clock)
    pending_document, _ = fixture.document("pending")
    other_document, other = fixture.document("other")
    candidate = fixture.dial.offers.candidate(pending_document, timeout=timeout)
    pending = asyncio.create_task(candidate.dial())
    try:
        assert fixture.respond(pending_document)
        await fixture.started["pending"].wait()
        if timeout == float("inf"):
            assert not clock.pending
            clock.advance(1000)
            await asyncio.sleep(0)
            assert not pending.done()
            fixture.ready["pending"].set()
            assert (await pending).answered
        else:
            assert len(clock.pending) == 1
            clock.advance(timeout)
            result = await pending
            assert result.disposition is dial_module.DialDisposition.TIMEOUT
            assert result.terminal_reason is attempt_module.TerminalReason.NO_ANSWER
            assert fixture.dial.offers.pending[pending_document.candidate_id].closed
            assert not fixture.dial.offers.pending[pending_document.candidate_id]._prepare_slot
        assert not clock.pending
        assert fixture.session.live and fixture.dial.operation.current
        assert not fixture.dial.offers.pending[other_document.candidate_id].closed
        assert fixture.respond(other_document)
        fixture.ready["other"].set()
        assert (await other.dial()).answered
        assert fixture.contacts.count("account") == 2
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        await fixture.close()


@pytest.mark.asyncio
async def test_ready_wait_keeps_sip_offer_alive_and_sip_may_win():
    fixture = DialFixture()
    document, browser = fixture.document("tab-one")
    sip_ready = asyncio.Event()
    phone, sip = fixture.phone(ready=sip_ready)
    task = asyncio.create_task(dial_module.DialForkController(fixture.session,
        (fixture.bind(document, browser), fixture.bind(phone, sip))).run(lambda *_: True))
    try:
        fixture.respond(document)
        await asyncio.wait_for(fixture.started["tab-one"].wait(), 1)
        assert not fixture.dial.adoption.done()
        assert fixture.closed == []
        sip_ready.set()
        result = await asyncio.wait_for(task, 1)
        assert result.winner.candidate_id == "sip"
        assert fixture.dial.adoption.result().payload is phone
        assert not fixture.dial.owns_adoption(document)
        assert fixture.closed == []
        assert fixture.contacts.count("account") == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await fixture.close()


@pytest.mark.asyncio
async def test_no_loser_closes_until_ready_offer_really_commits():
    fixture = DialFixture()
    document, browser = fixture.document("tab-one")
    phone, sip = fixture.phone(ready=asyncio.Event())
    committing, finish = asyncio.Event(), asyncio.Event()
    async def pause(_payload):
        committing.set()
        await finish.wait()
    task = asyncio.create_task(dial_module.DialForkController(fixture.session,
        (fixture.bind(document, browser, before_commit=pause), fixture.bind(phone, sip))).run(lambda *_: True))
    try:
        fixture.respond(document)
        fixture.ready["tab-one"].set()
        await asyncio.wait_for(committing.wait(), 1)
        assert fixture.closed == []
        assert not fixture.dial.adoption.done()
        finish.set()
        result = await asyncio.wait_for(task, 1)
        assert result.winner.candidate_id == document.candidate_id
        assert fixture.closed == ["sip"]
        receipt = await fixture.dial.offers.wait_for_adoption("account", "tab-one")
        assert receipt.current and receipt.payload is document
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await fixture.close()


@pytest.mark.asyncio
async def test_failed_document_does_not_decline_sibling_document_or_presence():
    fixture = DialFixture()
    failed, first = fixture.document("tab-one")
    winner, second = fixture.document("tab-two")
    task = asyncio.create_task(dial_module.DialForkController(fixture.session,
        (fixture.bind(failed, first), fixture.bind(winner, second))).run(lambda *_: True))
    try:
        fixture.respond(failed, action="decline", reason="media_incompatible")
        assert not fixture.dial.offers.pending[winner.candidate_id].response.done()
        assert fixture.contacts.count("account") == 2
        fixture.respond(winner)
        fixture.ready["tab-two"].set()
        result = await asyncio.wait_for(task, 1)
        assert result.winner.candidate_id == winner.candidate_id
        with pytest.raises(RuntimeError):
            await fixture.dial.offers.wait_for_adoption("account", "tab-one")
        assert (await fixture.dial.offers.wait_for_adoption("account", "tab-two")).current
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await fixture.close()


@pytest.mark.asyncio
async def test_cancelled_answer_waiter_cannot_cancel_its_dial_offer():
    fixture = DialFixture()
    document, browser = fixture.document("tab-one")
    fixture.respond(document)
    response_waiter = asyncio.create_task(fixture.dial.offers.wait_for_adoption("account", "tab-one"))
    response_waiter.cancel()
    await asyncio.gather(response_waiter, return_exceptions=True)
    fixture.ready["tab-one"].set()
    try:
        result = await dial_module.DialForkController(fixture.session,
            (fixture.bind(document, browser),)).run(lambda *_: True)
        assert result.outcome.answered
        assert (await fixture.dial.offers.wait_for_adoption("account", "tab-one")).current
    finally:
        await fixture.close()


@pytest.mark.asyncio
async def test_revoked_preparation_never_commits_after_ready():
    fixture = DialFixture()
    document, browser = fixture.document("tab-one")
    fixture.respond(document)
    task = asyncio.create_task(dial_module.DialForkController(fixture.session,
        (fixture.bind(document, browser),)).run(lambda *_: True))
    try:
        await asyncio.wait_for(fixture.started["tab-one"].wait(), 1)
        fixture.dial.operation.revoke()
        fixture.ready["tab-one"].set()
        result = await asyncio.wait_for(task, 1)
        assert not result.outcome.answered
        assert not fixture.session.legs
        assert fixture.prepared[document.candidate_id].retired
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await fixture.close()


@pytest.mark.asyncio
async def test_all_acceptance_adopts_two_document_outputs_for_one_account():
    fixture = DialFixture(acceptance_limit=None)
    first, a = fixture.document("tab-one")
    second, b = fixture.document("tab-two")
    for payload in (first, second):
        fixture.respond(payload)
        fixture.ready[payload.media_client_id].set()
    try:
        result = await dial_module.DialForkController(fixture.session,
            (fixture.bind(first, a), fixture.bind(second, b))).run_all(lambda *_: True)
        assert len(result.answered) == 2
        assert len(fixture.dial.adoptions) == 2
        assert fixture.dial.owns_adoption(first) and fixture.dial.owns_adoption(second)
        assert (await fixture.dial.offers.wait_for_adoption("account", "tab-one")).leg is not (
            await fixture.dial.offers.wait_for_adoption("account", "tab-two")).leg
    finally:
        await fixture.close()


@pytest.mark.asyncio
async def test_document_command_checks_captured_connection_and_ha_user():
    fixture = DialFixture()
    document, _ = fixture.document("tab-one", user="alice")
    try:
        assert fixture.dial.offers.require_user("account", "tab-one", "alice") is not None
        with pytest.raises(RuntimeError):
            fixture.dial.offers.require_user("account", "tab-one", "bob")
        fixture.contacts.acquire("account", "tab-one", object(), "alice")
        assert not fixture.respond(document)
        with pytest.raises(RuntimeError):
            fixture.dial.offers.require_user("account", "tab-one", "alice")
    finally:
        await fixture.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("disconnect_waiter", [False, True])
async def test_committed_worker_failure_remains_observable_after_dial_adoption(caplog, disconnect_waiter):
    from custom_components.voip_stack.core.task_cleanup import async_wait_for_owned_task

    fixture = DialFixture()
    phone, _ = fixture.phone()
    fault = RuntimeError("source answer failed after adoption")
    started = asyncio.get_running_loop().create_future()
    release = asyncio.Event()

    async def answer():
        await release.wait()
        raise fault

    async def commit(payload):
        leg = PreparedPort(fixture.registry, fixture.session, payload).commit()
        fixture.dial.adopt(payload, leg)
        worker = fixture.session.create_task(answer(), name="adopted-source-answer")
        started.set_result(worker)
        await async_wait_for_owned_task(worker)

    waiter = asyncio.create_task(fixture.dial.commit_offer(phone, commit))
    try:
        worker = await asyncio.wait_for(started, 1)
        if disconnect_waiter:
            waiter.cancel()
            assert await asyncio.wait_for(waiter, 1)
            assert not worker.done() and fixture.dial.owns_adoption(phone)
        release.set()
        with pytest.raises(RuntimeError) as failed:
            await worker
        assert failed.value is fault
        assert await asyncio.wait_for(waiter, 1)
        failures = fixture.session.task_failures
        assert any(outcome.task_name == worker.get_name() and outcome.detail == str(fault)
                   for outcome in failures)
        reports = [record for record in caplog.records
                   if record.name == attempt_module.__name__ and record.levelname == "ERROR"]
        if disconnect_waiter:
            assert not reports
        else:
            assert len(reports) == 1 and reports[0].exc_info[1] is fault
    finally:
        release.set()
        await asyncio.gather(waiter, return_exceptions=True)
        await fixture.close()


@pytest.mark.asyncio
async def test_adoption_waits_for_outer_publication_and_rolls_back_with_membership():
    fixture = DialFixture()
    document, _ = fixture.document("tab-one")
    prepared = PreparedPort(fixture.registry, fixture.session, document)
    try:
        def rejected_publication():
            participant = prepared.commit()
            fixture.dial.adopt(document, participant)
            assert fixture.dial.owns_adoption(document)
            assert not fixture.dial.adoption.done()
            assert not fixture.dial.offers.pending[document.candidate_id].completion.done()
            raise RuntimeError("The topology publication failed")

        with pytest.raises(RuntimeError, match="topology publication failed"):
            fixture.dial.operation.commit(rejected_publication)
        assert not fixture.session.legs
        assert not prepared.committed
        assert not fixture.dial.owns_adoption(document)
        assert not fixture.dial.adoption.done()
        assert not fixture.dial.offers.pending[document.candidate_id].completion.done()
        assert fixture.dial.accepting

        fixture.dial.operation.commit(lambda: fixture.dial.adopt(document, prepared.commit()))
        assert (await fixture.dial.offers.wait_for_adoption("account", "tab-one")).current
    finally:
        await fixture.close()


@pytest.mark.asyncio
async def test_adopted_document_survives_offer_cleanup_but_waits_for_actual_answer():
    fixture = DialFixture()
    document, _ = fixture.document("tab-one")
    prepared = PreparedPort(fixture.registry, fixture.session, document)
    try:
        fixture.dial.operation.commit(lambda: fixture.dial.adopt(
            document, prepared.commit(), complete=False))
        assert fixture.dial.adoption.result().current
        assert not fixture.dial.accepting
        completion = fixture.dial.offers.pending[document.candidate_id].completion
        assert not completion.done()
        await fixture.dial.close_offers()
        assert not completion.done()
        fixture.dial.complete_adoption(document)
        assert (await fixture.dial.offers.wait_for_adoption("account", "tab-one")).current
    finally:
        await fixture.close()


@pytest.mark.asyncio
async def test_late_answer_completion_cannot_claim_successor_application():
    fixture = DialFixture()
    document, _ = fixture.document("tab-one")
    prepared = PreparedPort(fixture.registry, fixture.session, document)
    try:
        fixture.dial.operation.commit(lambda: fixture.dial.adopt(
            document, prepared.commit(), complete=False))
        receipt = fixture.dial.adoption.result()
        successor = ApplicationOwner(fixture.session)
        fixture.session.control.bind_application(successor)
        assert not receipt.current
        with pytest.raises(RuntimeError):
            fixture.dial.complete_adoption(document)
        assert fixture.session.control.application is successor
        assert fixture.session.live
        await fixture.dial.close()
        with pytest.raises(RuntimeError, match="answered_elsewhere"):
            await fixture.dial.offers.wait_for_adoption("account", "tab-one")
        assert fixture.session.control.application is successor
    finally:
        await fixture.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("completion_pending", [False, True], ids=["offer-cleanup", "answer-completion"])
async def test_successor_fork_commits_while_previous_offer_cleanup_is_pending(monkeypatch, completion_pending):
    _retained_fork_module = load_voip_stack_module("ha.composition.routing.ring_group_fork")
    fixture = DialFixture()
    session = fixture.session
    previous = fixture.dial
    entered, finish = asyncio.Event(), asyncio.Event()
    close_offers = previous.close_offers

    async def delayed_close_offers():
        entered.set()
        await finish.wait()
        await close_offers()

    if not completion_pending:
        monkeypatch.setattr(previous, "close_offers", delayed_close_offers)

    async def run(gate, identity):
        payload, candidate = fixture.phone(identity)

        async def adopt(value):
            def commit():
                leg = PreparedPort(fixture.registry, session, value).commit()
                session.install_conversation_control("bridge")
                gate.adopt(value, leg)
            gate.operation.commit(commit)
            if gate is previous and completion_pending:
                entered.set()
                await finish.wait()

        return await run_pickup_fork(session, [candidate],
            {candidate.candidate_id: payload}, invite=None,
            commit_winner=lambda *_: True,
            adopt_winner=adopt, overall_timeout=1)

    old_task = asyncio.create_task(run(previous, "first"))
    successor = None
    try:
        await asyncio.wait_for(entered.wait(), 1)
        assert previous.adoption.result().current
        assert not previous.operation.current and not old_task.done()
        successor = attempt_module.DialAttempt(session, offers=DocumentOffers(current=lambda _: True))
        result, owner = await asyncio.wait_for(run(successor, "second"), 1)
        receipt = successor.adoption.result()
        assert result.winner.candidate_id == "second" and owner is successor
        assert session.artifacts.dial_attempt is successor and receipt.current
        assert not previous.adoption.result().current
        for gate in (previous, successor):
            assert len([item for item in session.resources if item.value is gate]) == 1

        finish.set()
        await asyncio.wait_for(old_task, 1)
        assert session.artifacts.dial_attempt is successor and receipt.current
        assert fixture.registry.get_session(session.call_id) is session
        assert session.legs["second"] is receipt.leg and not receipt.leg.closed
    finally:
        finish.set()
        if not old_task.done():
            old_task.cancel()
        await asyncio.gather(old_task, return_exceptions=True)
        if successor is not None:
            await successor.close()
        await fixture.close()


@pytest.mark.asyncio
async def test_external_completion_only_acknowledges_its_exact_committed_receipt():
    fixture = DialFixture()
    phone, _ = fixture.phone()
    try:
        participant = PreparedPort(fixture.registry, fixture.session, phone).commit()
        receipt = fixture.dial.adopt(phone, participant, complete=False)
        assert fixture.dial.accept_committed(receipt) is receipt
        fixture.session.install_conversation_control("successor")
        assert not receipt.current
        assert fixture.dial.accept_committed(receipt) is receipt
        assert fixture.session.owner == "successor"
        forged = attempt_module.DialAdoption(fixture.session, phone, participant)
        with pytest.raises(RuntimeError, match="no current commit receipt"):
            fixture.dial.accept_committed(forged)
        assert fixture.dial.adoptions[id(phone)] is receipt
    finally:
        await fixture.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", ["leg", "grant", "control"])
async def test_failed_document_offer_cannot_retire_a_successor_participant(replacement):
    endpoint_types = load_voip_stack_module("pbx.account.phone_endpoint")
    endpoints = load_voip_stack_module("pbx.account.endpoint_registry").EndpointRegistry()
    endpoints.register(endpoint_types.PhoneEndpoint("account", "Account",
        kind=endpoint_types.EndpointKind.BROWSER))
    fixture = DialFixture()
    registry, session = fixture.registry, fixture.session
    registry.bind_endpoint_registry(endpoints)
    participant = registry.add_leg(session.call_id, "browser:account", kind=LegKind.BROWSER, role='browser_phone',
        endpoint_id="account", state="ringing")
    participant.media_client_id = "old-document"
    assert registry.claim_endpoint(session.call_id, "account", role="group_candidate")
    binding = bind_document_controller(registry, session.call_id, leg_id=participant.leg_id,
        document_id="old-document", user_id="owner")
    payload, candidate = fixture.document("old-document")
    offer = fixture.dial.offers.pending[payload.candidate_id]
    assert offer.participant is participant and offer.controller_grant is binding.grant
    assert fixture.respond(payload, action="decline")
    if replacement == "leg":
        registry.remove_leg(session.call_id, participant.leg_id)
        successor = registry.add_leg(session.call_id, participant.leg_id, kind=LegKind.BROWSER, role='browser_phone',
            endpoint_id="account", state="ringing")
    else:
        successor = participant
    if replacement in {"leg", "grant"}:
        successor.media_client_id = "new-document"
        binding = bind_document_controller(registry, session.call_id, leg_id=successor.leg_id,
            document_id="new-document", user_id="owner")
    else:
        session.install_conversation_control("successor")
    phase, revision, control = successor.phase, session.revision, session.control
    try:
        outcome = await candidate.dial()
        assert not outcome.answered and offer.closed and offer.completion.done()
        assert session.legs[successor.leg_id] is successor and successor.phase is phase
        assert session.controllers.document_grant_for(successor.leg_id) is binding.grant
        assert session.control is control and session.revision == revision
        assert session.endpoint_claims["account"] == "group_candidate"
        assert endpoints.require("account").active_call_id == session.call_id
    finally:
        await fixture.close()
        await registry.shutdown()
