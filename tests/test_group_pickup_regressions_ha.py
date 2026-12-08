"""Real fork/route owners for browser-only group pickup and rollback."""

from custom_components.voip_stack.pbx.call.pending_route import PendingRoute

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from tests.terminal_test_inputs import legacy_intent_from


import asyncio
from contextlib import asynccontextmanager
import socket
from types import SimpleNamespace

import pytest
from homeassistant.core import ServiceCall, callback
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.pbx.dial.dial_fork import DialDisposition
from custom_components.voip_stack.pbx.plan.ring_settings import ForkStrategy
from custom_components.voip_stack.pbx.call.session import CallSession
from custom_components.voip_stack.drivers.ws.dial import BrowserLeg
from custom_components.voip_stack.ha.composition.routing.ring_group_fork import build_ring_group_fork
from custom_components.voip_stack.pbx.dial.pickup_fork import run_pickup_fork
from custom_components.voip_stack.ha.services.pickup import pickup_phone
from custom_components.voip_stack.ha.automation.route_decisions import set_pending_route_decision
from custom_components.voip_stack.pbx.call.route_selection import DestinationSelection, RouteChoice
from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
from custom_components.voip_stack.ha.presentation.phone_state import phone_states
from .native_document_test_inputs import (
    answer_call, begin_call, drain_tasks, exchange_pcm, ready_audio,
    register_documents, until as native_until,
)
from .test_automation_originate_ha import assert_call_resources_released
from .test_trunk_calls_ha import trunks as trunks, lab as lab

pytestmark = pytest.mark.ha


async def until(predicate):
    async with asyncio.timeout(1):
        while not predicate():
            await asyncio.sleep(0)


@asynccontextmanager
async def reference_group(*, call_id="group", mixed=False):
    """Supply contacts and native ports; the real Dial owns every decision."""
    from custom_components.voip_stack.pbx.account.browser_documents import BrowserDocuments
    from custom_components.voip_stack.pbx.dial.dial_fork import DialCandidate
    from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
    from custom_components.voip_stack.pbx.call.causes import TerminalReason
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent
    from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
    from tests.support.reference_driver import BackendFactory, PortDriver, prepare_connection
    from tests.support.virtual_clock import VirtualClock

    clock = VirtualClock()
    registry = CallRegistry(allow_dark_sessions=True, clock=clock)
    endpoints = EndpointRegistry()
    registry.bind_endpoint_registry(endpoints)
    registry.connection_factory = BackendFactory()
    session = registry.upsert(call_id, state="ringing")
    ports, preparations, payloads, tasks, commits, closes = {}, {}, {}, [], [], []

    def add_port(endpoint_id, *, role="callee"):
        endpoints.register(PhoneEndpoint(endpoint_id, endpoint_id, kind="browser"))
        assert registry.claim_endpoint(session.call_id, endpoint_id,
                                       role="source" if role == "caller" else "group_candidate")
        leg = registry.add_leg(session.call_id, "port:" + endpoint_id,
                               kind=LegKind.SIP, role=role, endpoint_id=endpoint_id, state="ringing")
        driver = leg.bind_driver(PortDriver(registry, session, leg))
        registry.attach_leg_media(session.call_id, leg.leg_id, "audio", driver.port)
        ports[endpoint_id] = driver
        return driver

    source = add_port("source", role="caller")
    browser_driver = add_port("A")
    documents = BrowserDocuments()
    contact = documents.acquire("A", "document-A", object(), "owner")
    browser = BrowserLeg("A", "A", "A", "a", media_client_id=contact.document_id,
                         presence_record=contact, presence_token=contact.token)
    audio_ready, prepared_audio = asyncio.Event(), asyncio.Event()
    route = asyncio.get_running_loop().create_future()
    PendingRoute(future=route).publish(registry, session.call_id)

    async def prepare_document(payload, choice):
        assert payload is browser
        assert choice.endpoint_id == browser.endpoint_id
        assert choice.media_client_id == contact.document_id
        await audio_ready.wait()
        prepared = await prepare_connection(session, source, browser_driver)
        preparations[payload.candidate_id] = prepared
        prepared_audio.set()
        return prepared

    candidates, payloads, dial = build_ring_group_fork(
        sip_port=5060, session=session,
        document_current=lambda payload: documents.is_current(payload.presence_record),
        prepare_browser=prepare_document, route_future=route, attempts=[],
        browser_legs=[browser], preflight_failures=[],
        claims=(registry.endpoint_claim_receipt(session.call_id, browser.endpoint_id),),
    )
    dial.offers.bind_participant(browser, browser_driver.leg, None)

    async def pending_reference():
        await asyncio.Future()

    async def close_reference(mode):
        closes.append("ordinary")
        await ports["ordinary"].leg.close(mode.value)

    if mixed:
        add_port("ordinary")
        candidates.append(DialCandidate("reference:ordinary", pending_reference,
                                        close_reference, tier=1))

    def external_payload(endpoint_id):
        add_port(endpoint_id)
        return SimpleNamespace(candidate_id="reference:" + endpoint_id, endpoint_id=endpoint_id)

    async def adopt(payload):
        driver = ports[payload.endpoint_id]
        prepared = preparations.get(payload.candidate_id)
        if prepared is None:
            prepared = await prepare_connection(session, source, driver)
            preparations[payload.candidate_id] = prepared
        prepared.commit(publish=lambda _connection: dial.adopt(payload, driver.leg))
        await prepared.complete()

    def start(**policy):
        task = asyncio.create_task(run_pickup_fork(
            session, candidates, payloads, invite=None,
            adopt_winner=adopt,
            commit_winner=lambda winner, _: commits.append(winner.candidate_id) or True,
            **policy,
        ))
        tasks.append(task)
        return task

    def answer_document():
        assert dial.offers.respond(RouteChoice(action="answer_ha", endpoint_id="A",
                                                media_client_id=contact.document_id))
        audio_ready.set()

    def assert_connection(payload):
        receipt = dial.adoption.result()
        driver = ports[payload.endpoint_id]
        prepared = preparations[payload.candidate_id]
        assert receipt.current and receipt.payload is payload and receipt.leg is driver.leg
        assert prepared.receipt.current
        assert prepared.receipt.participants == (source.leg, driver.leg)
        assert session.legs[source.leg.leg_id] is source.leg and source.leg.driver is source
        assert session.legs[driver.leg.leg_id] is driver.leg and driver.leg.driver is driver
        source.port.dispatch(b"source frames", None)
        driver.port.dispatch(b"answerer frames", None)
        assert prepared.relay.received == [b"source frames", b"answerer frames"]

    try:
        yield SimpleNamespace(session=session, registry=registry, clock=clock,
            source=source, browser=browser, browser_driver=browser_driver, dial=dial,
            route=route, candidates=candidates, commits=commits, closes=closes,
            prepared_audio=prepared_audio, start=start, external_payload=external_payload,
            answer_document=answer_document, assert_connection=assert_connection)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        retained = tuple(resource.name for resource in session.resources)
        result = await session.terminate(TerminationIntent(TerminalReason.CANCELLED))
        assert not result.errors
        assert set(retained) <= set(result.closed_resources)
        assert all(driver.leg.closed and driver.port.closes == 1 for driver in ports.values())
        assert not session.tasks and not session.cleanup_tasks and not session.endpoint_claims
        assert not clock.pending
        documents.close()


@pytest.mark.parametrize("strategy", [ForkStrategy.PARALLEL, ForkStrategy.SEQUENTIAL])
@pytest.mark.parametrize("ticket_state", ["pending", "committed", "withdrawn"])
async def test_browser_only_owned_fork_confirms_before_retiring_route(
    hass, strategy, ticket_state
):
    async with reference_group(call_id="browser-group") as group:
        gate, route, commits = group.dial, group.route, group.commits
        assert [candidate.candidate_id for candidate in group.candidates if not candidate.control] == [
            group.browser.candidate_id]
        assert [candidate.candidate_id for candidate in group.candidates if candidate.control] == [
            "caller:route-control"]
        task = group.start(strategy=strategy, overall_timeout=1, step_timeout=0.1)
        ticket = gate.submit("picker")
        payload = group.external_payload("picker")
        if ticket_state == "committed":
            ticket.payload = payload
            ticket.finish(True)
        elif ticket_state == "withdrawn":
            ticket.finish(False)
        if ticket_state == "withdrawn":
            await until(lambda: gate.current is ticket)
            await asyncio.sleep(0)
            assert not task.done(), "withdrawn pickup must not retire the browser group"
            assert not route.done(), "original browser answer must remain available"
            group.answer_document()
        else:
            assert await asyncio.wait_for(asyncio.shield(ticket.selected), 0.5), (
                "pickup must be selected before fork commit"
            )
            if ticket_state == "pending":
                assert not route.done() and not commits
                ticket.payload = payload
                ticket.finish(True)
        result, _ = await task
        assert result.outcome.disposition is DialDisposition.ANSWERED
        assert result.winner.candidate_id == (
            group.browser.candidate_id
            if ticket_state == "withdrawn"
            else "external:pickup"
        )
        assert ticket.accepted == (ticket_state != "withdrawn")
        assert len(commits) == 1
        group.assert_connection(group.browser if ticket_state == "withdrawn" else payload)


@asynccontextmanager
async def prepare_browser_group(runtime, user, *, strategy=ForkStrategy.PARALLEL,
                                mixed=False, clock=None, overall_timeout=5):
    """Start the actual HA route and document source; expose its admitted Dial."""
    from custom_components.voip_stack.pbx.call.causes import TerminalReason
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    source = PhoneEndpoint("group-source", "Caller", device_id="device-group-source",
        kind="browser", availability="available", capabilities=frozenset({"audio", "dtmf"}))
    endpoints = tuple(PhoneEndpoint("browser-" + name, name, device_id="device-" + name,
        kind="browser", availability="available", capabilities=frozenset({"audio", "dtmf"}))
        for name in ("A", "B", "C"))
    phones = (source, *endpoints)
    documents = {phone.endpoint_id: "document-" + phone.endpoint_id for phone in phones}
    context = await register_documents(runtime, phones, user, tuple(documents.values()))
    for phone in runtime.phones:
        phone.auto_answer = False
    group = RosterEntry("NativePickupGroup", ha_bridge=True, metadata={
        "group_type": "ring", "members": (["bedroom0"] if mixed else []) +
            [phone.sip_uri_user for phone in endpoints[:2]],
        "ring_policy": {"strategy": strategy.value,
            "overall_timeout": overall_timeout, "step_timeout": overall_timeout},
    })
    runtime.roster.append(group)
    runtime.runtime.directory.replace(runtime.roster)
    previous_clock, tasks = runtime.calls.clock, []
    if clock is not None:
        runtime.calls.clock = clock
    try:
        session, audio, command = await begin_call(runtime, source, group.display_name,
            documents[source.endpoint_id], context, tasks, receive_video=False)
        await native_until(lambda: session.artifacts.dial_attempt is not None
            and session.artifacts.pending_route is not None
            and all(phone.endpoint_id in session.participants.ring_endpoint_ids
                    for phone in endpoints[:2]), command=command)
        await command
        dial = session.artifacts.dial_attempt
        assert dial.session is session and dial.accepting
        if mixed:
            await asyncio.wait_for(runtime.phones[0].invited.wait(), 3)
        yield SimpleNamespace(session=session, route=session.artifacts.pending_route,
            dial=dial, endpoints=endpoints, source=source, audio=audio, tasks=tasks,
            documents=documents, context=context)
    finally:
        for current in tuple(runtime.calls.sessions.values()):
            await runtime.calls.terminate_call_wait(current.call_id,
                intent=TerminationIntent(TerminalReason.LOCAL_HANGUP, detail="test_cleanup"))
        await drain_tasks(tasks)
        runtime.calls.clock = previous_clock
        assert_call_resources_released(runtime)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_declined_browser_pickup_retries_preserve_canonical_state(trunks, hass_admin_user):
    runtime = trunks
    from custom_components.voip_stack.ha.web.websocket_api import CALL_EVENT

    async with prepare_browser_group(runtime, hass_admin_user) as group:
        session, route, gate = group.session, group.route, group.dial
        a, b, c = group.endpoints
        old_leg = find_document_participant(session, a.endpoint_id)
        assert old_leg is not None
        await runtime.hass.services.async_call("voip_stack", "decline", {
            "call_id": session.call_id, "device_id": a.device_id,
        }, blocking=True, context=group.context)
        await native_until(lambda: phone_states(runtime.hass)[a.endpoint_id]["state"] == "idle")
        assert old_leg.state == "declined" and not a.active_call_id
        before = (route.ring_group_endpoint_ids, session.participants.ring_endpoint_ids,
            tuple(gate.offers.legs))
        await runtime.hass.async_block_till_done()
        events = []
        unsubscribe = runtime.hass.bus.async_listen(
            CALL_EVENT, callback(lambda event: events.append(event.data))
        )
        revision = session.revision
        try:
            for _ in range(3):
                call = ServiceCall(runtime.hass, "voip_stack", "pickup", {
                    "device_id": a.device_id, "media_client_id": group.documents[a.endpoint_id],
                    "answer_timeout": 0.1,
                }, context=group.context)
                with pytest.raises(ServiceValidationError):
                    await pickup_phone(call, a, session)
                await runtime.hass.async_block_till_done()
                assert session.revision == revision
                assert not [event for event in events if event.get("endpoint_id") == a.endpoint_id]
                assert old_leg.state == "declined", "failed pickup must restore the declined leg"
                assert (route.ring_group_endpoint_ids, session.participants.ring_endpoint_ids,
                    tuple(gate.offers.legs)) == before
                assert a.endpoint_id not in session.endpoint_claims
                assert not runtime.runtime.endpoints.require(a.endpoint_id).active_call_id
                assert phone_states(runtime.hass)[a.endpoint_id]["state"] == "idle"
                assert phone_states(runtime.hass)[b.endpoint_id]["state"] == "ringing"
                assert not route.future.done()
        finally:
            unsubscribe()
        callee = await answer_call(runtime, session, b, group.documents[b.endpoint_id],
            group.context, group.tasks, accept_video=False)
        adopted = gate.adoption.result()
        assert adopted.current and adopted.leg is find_document_participant(session, b.endpoint_id)
        assert runtime.calls.resource_for(session.call_id, "relay").connected
        await exchange_pcm(group.audio.socket, callee.socket, 73)
        fresh, _audio, command = await begin_call(runtime, a, c.name,
            group.documents[a.endpoint_id], group.context, group.tasks, receive_video=False)
        await native_until(lambda: phone_states(runtime.hass)[c.endpoint_id]["state"] == "ringing",
            command=command)
        await command
        assert fresh is not session
        assert runtime.runtime.endpoints.require(a.endpoint_id).active_call_id == fresh.call_id


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize(
    "failure",
    [
        "resolve",
        "answer",
        "cancel",
        "other_winner",
        "new_generation",
        "observation",
        "concurrent_member",
    ],
)
@pytest.mark.parametrize("existing_leg", [False, True])
async def test_browser_candidate_rollback_is_attempt_and_generation_scoped(
    trunks, monkeypatch, failure, existing_leg, hass_admin_user
):
    from custom_components.voip_stack.ha.media import pickup_offers
    from custom_components.voip_stack.ha.services.browser_commands import bind_service_call_controller
    from custom_components.voip_stack.pbx.call.session import SessionHandoff
    from custom_components.voip_stack.pbx.dial.dial_fork import LegCloseMode
    from custom_components.voip_stack.pbx.call.activity import CallActivityKind
    from custom_components.voip_stack.pbx.call.phases import LegPhase
    from custom_components.voip_stack.pbx.call.causes import TerminalReason
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent
    from custom_components.voip_stack.ha.web.websocket_api import CALL_EVENT
    from .browser_document_test_inputs import connect_browser

    runtime = trunks
    async with prepare_browser_group(runtime, hass_admin_user) as group:
        session, route, gate = group.session, group.route, group.dial
        _, b, c = group.endpoints
        prior_leg = previous_candidate = None
        if existing_leg:
            # A terminal occurrence is retained history, not another live
            # document offer. Its identity must survive a later failed pickup.
            with runtime.calls.state_operation():
                runtime.calls.observe_leg(session.call_id, "browser:" + c.endpoint_id,
                    kind=LegKind.BROWSER, role='browser_phone', endpoint_id=c.endpoint_id, state="cancelled")
                prior_leg = session.legs["browser:" + c.endpoint_id]
                previous_candidate = BrowserLeg(c.name, c.endpoint_id, c.name, c.device_id,
                    media_client_id="retired-picker-document")
                gate.offers.legs.append(previous_candidate)
                route.ring_group_endpoint_ids = (*route.ring_group_endpoint_ids, c.endpoint_id)
                session.update_participants(ring_endpoint_ids=(
                    *session.participants.ring_endpoint_ids, c.endpoint_id))
        prior_identity = (prior_leg.driver, prior_leg.media, prior_leg.phase) if prior_leg else None
        await runtime.hass.async_block_till_done()
        events, committed, journal, closes = [], [], [], []
        unsubscribe = runtime.hass.bus.async_listen(
            CALL_EVENT, callback(lambda event: events.append(event.data)))
        unsubscribe_state = runtime.calls.subscribe_state(committed.append)
        unsubscribe_committed = runtime.calls.subscribe_committed(journal.append)
        before_members = route.ring_group_endpoint_ids
        before_participants = session.participants.ring_endpoint_ids
        before_controllers = session.controllers
        before_revision = session.revision
        document_resource = f"softphone_media_endpoint:{c.endpoint_id}"
        playback_resource = f"document_playback:{c.endpoint_id}"
        before_document = runtime.calls.resource_for(session.call_id, document_resource)
        before_playback = runtime.calls.resource_for(session.call_id, playback_resource)
        native_prepare = pickup_offers.prepare_browser_pickup_offer
        native_document = gate.offers.prepare
        entered, release = asyncio.Event(), asyncio.Event()
        failed_preparations, extra = [], []
        fresh = None

        async def capture_offer(operation, **adapter):
            offer = await native_prepare(operation, **adapter)
            if operation.session is not session or operation.admission.endpoint_id != c.endpoint_id:
                return offer
            closes.append(offer.candidate.close)
            return offer

        async def resolve_document(leg, choice):
            if leg.endpoint_id == c.endpoint_id and failure == "resolve":
                raise ServiceValidationError("injected document preparation refusal")
            prepared = await native_document(leg, choice)
            if prepared.session is not session or leg.endpoint_id != c.endpoint_id:
                return prepared
            # The real leg, grant and audio port are already bound to this
            # candidate. Interrupt the return to Dial before it can adopt them.
            assert gate.offers.pending[leg.candidate_id].prepared is prepared
            assert not prepared.committed
            failed_preparations.append(prepared)
            entered.set()
            await release.wait()
            raise ServiceValidationError("injected document preparation failure")

        monkeypatch.setattr(pickup_offers, "prepare_browser_pickup_offer", capture_offer)
        monkeypatch.setattr(gate.offers, "prepare", resolve_document)
        if failure == "observation":
            native_observe = runtime.calls.observe_leg
            def fail_observation(call_id, leg_id, **kwargs):
                result = native_observe(call_id, leg_id, **kwargs)
                if (call_id == session.call_id and kwargs.get("endpoint_id") == c.endpoint_id
                        and kwargs.get("state") == "ringing"):
                    raise ServiceValidationError("injected participant admission failure")
                return result
            monkeypatch.setattr(runtime.calls, "observe_leg", fail_observation)
        call = ServiceCall(runtime.hass, "voip_stack", "pickup", {
            "device_id": c.device_id, "media_client_id": group.documents[c.endpoint_id],
            "answer_timeout": 2,
        }, context=group.context)
        task = asyncio.create_task(pickup_phone(call, c, session))
        group.tasks.append(task)
        try:
            if failure not in {"resolve", "observation"}:
                await native_until(entered.is_set, command=task)
                if failure == "answer":
                    await ready_audio(runtime, c.endpoint_id, group.documents[c.endpoint_id],
                        group.tasks, call_id=session.call_id, command=task)
                    release.set()
                elif failure == "cancel":
                    task.cancel()
                elif failure == "other_winner":
                    losing_document = await ready_audio(runtime, c.endpoint_id,
                        group.documents[c.endpoint_id], group.tasks, call_id=session.call_id,
                        command=task)
                    callee = await answer_call(runtime, session, b, group.documents[b.endpoint_id],
                        group.context, group.tasks, accept_video=False)
                    winner = gate.adoption.result()
                    assert winner.current
                    winner_participants = session.participants
                    winner_route = session.artifacts.pending_route
                elif failure == "new_generation":
                    await runtime.calls.terminate_call_wait(session.call_id,
                        intent=TerminationIntent(TerminalReason.LOCAL_HANGUP))
                    fresh = runtime.calls.upsert(session.call_id, state="ringing")
                    runtime.calls.claim_endpoint(fresh.call_id, c.endpoint_id)
                    runtime.calls.bind_controller(fresh.call_id,
                        user_id=hass_admin_user.id, endpoint_id=c.endpoint_id)
                elif failure == "concurrent_member":
                    d = PhoneEndpoint("browser-D", "D", kind="browser", device_id="device-D",
                        availability="available", capabilities=frozenset({"audio"}))
                    runtime.runtime.endpoints.register(d)
                    document = connect_browser(runtime.runtime, d.endpoint_id,
                        document_id="document-D", user_id=hass_admin_user.id)
                    d_call = ServiceCall(runtime.hass, "voip_stack", "pickup", {
                        "device_id": d.device_id, "media_client_id": "document-D",
                    }, context=group.context)
                    # This is an independently admitted ring member, not a
                    # second pickup bypassing the Call's current admission.
                    payload = BrowserLeg(d.name, d.endpoint_id, d.name, d.device_id,
                        media_client_id=document.document_id,
                        presence_token=document.token, presence_record=document)
                    with SessionHandoff(runtime.calls, session):
                        assert runtime.calls.claim_endpoint(session.call_id,
                            d.endpoint_id, role="group_candidate")
                        receipt = runtime.calls.endpoint_claim_receipt(session.call_id, d.endpoint_id)
                        assert receipt.current
                        gate.retain_claim(receipt)
                        gate.offers.legs.append(payload)
                        route.ring_group_endpoint_ids = (*route.ring_group_endpoint_ids, d.endpoint_id)
                        session.update_participants(ring_endpoint_ids=(
                            *session.participants.ring_endpoint_ids, d.endpoint_id))
                        runtime.calls.observe_leg(session.call_id, "browser:" + d.endpoint_id,
                            kind=LegKind.BROWSER, role='browser_phone', endpoint_id=d.endpoint_id,
                            state="ringing", generation=session.generation)
                        bind_service_call_controller(runtime.calls, session.call_id,
                            d_call, endpoint_id=d.endpoint_id)
                        candidate = gate.offers.candidate(payload)
                    extra.append(candidate)
                    d_leg = find_document_participant(session, d.endpoint_id)
                    d_claim = next(resource for resource in session.resources
                        if resource.name == "endpoint_claim:" + d.endpoint_id)
                    d_user = session.controllers.endpoint_user_ids.get(d.endpoint_id)
                    assert payload in gate.offers.legs and d_leg is not None
                    release.set()
            expected_failure = (asyncio.CancelledError
                if failure in {"cancel", "new_generation"} else ServiceValidationError)
            with pytest.raises(expected_failure):
                await task
            assert f"browser:{c.endpoint_id}:{group.documents[c.endpoint_id]}" not in gate.offers.pending
            await runtime.hass.async_block_till_done()
            if fresh is not None:
                assert fresh.generation != session.generation and closes
                before = (fresh.token, fresh.control, fresh.controllers,
                    dict(fresh.endpoint_claims), tuple(fresh.resources))
                # Deliver the exact predecessor's cleanup again after its Call-ID
                # has a new generation. It cannot revoke that new claim or user.
                await closes[0](LegCloseMode.CLOSE)
                assert (fresh.token, fresh.control, fresh.controllers,
                    dict(fresh.endpoint_claims), tuple(fresh.resources)) == before
                assert c.endpoint_id in fresh.endpoint_claims
                assert runtime.runtime.endpoints.require(c.endpoint_id).active_call_id == fresh.call_id
                return
            suffix = ("browser-D",) if failure == "concurrent_member" else ()
            if failure == "other_winner":
                assert session.artifacts.pending_route is winner_route
                assert session.participants is winner_participants
            else:
                assert route.ring_group_endpoint_ids == before_members + suffix
                assert session.participants.ring_endpoint_ids == before_participants + suffix
            if existing_leg:
                assert [leg for leg in gate.offers.legs if leg.endpoint_id == c.endpoint_id] == [previous_candidate]
                assert next(leg for leg in gate.offers.legs if leg.endpoint_id == c.endpoint_id) is previous_candidate
                assert session.legs[prior_leg.leg_id] is prior_leg
                assert prior_leg.state == "cancelled"
                assert (prior_leg.driver, prior_leg.media, prior_leg.phase) == prior_identity
            else:
                assert all(leg.endpoint_id != c.endpoint_id for leg in gate.offers.legs)
                assert all(leg.endpoint_id != c.endpoint_id for leg in session.legs.values())
            assert c.endpoint_id not in session.endpoint_claims
            assert not runtime.runtime.endpoints.require(c.endpoint_id).active_call_id
            assert all(prepared.retired and not prepared.committed for prepared in failed_preparations)
            withdrawals = [(record, activity) for record in journal
                if record.call_id == session.call_id and record.generation == session.generation
                for activity in record.activities
                if activity.kind is CallActivityKind.PARTICIPANT_RELEASED
                and activity.endpoint_id == c.endpoint_id]
            projected = [event for event in events if event.get("endpoint_id") == c.endpoint_id]
            if failure == "observation":
                assert session.revision == before_revision
                assert not withdrawals and not projected, "A rejected atomic admission publishes no occurrence"
                assert not any(c.endpoint_id in snapshot.participants for snapshot in committed)
            else:
                assert len(withdrawals) == 1, "A failed pickup commits one participant withdrawal"
                record, activity = withdrawals[0]
                assert activity.cause is TerminalReason.CANCELLED
                assert c.endpoint_id not in record.snapshot.participants
                assert all(leg.endpoint_id != c.endpoint_id
                    or leg.phase in {LegPhase.CLOSING, LegPhase.CLOSED}
                    for leg in record.snapshot.legs)
                terminal_events = [event for event in projected if event.get("state") == "cancelled"]
                assert len(terminal_events) == 1
                assert terminal_events[0]["reason"] == "cancelled"
                assert terminal_events[0]["call_id"] == record.call_id
                assert terminal_events[0]["generation"] == record.generation
                assert terminal_events[0]["sequence"] == record.snapshot.sequence
            assert all(event.get("event_type") != "answered" for event in projected)
            assert phone_states(runtime.hass)[c.endpoint_id]["state"] == "idle"
            assert find_document_participant(session, b.endpoint_id).phase is not LegPhase.CLOSED
            assert session.controllers.context is before_controllers.context
            assert session.controllers.endpoint_user_ids.get(c.endpoint_id) == before_controllers.endpoint_user_ids.get(c.endpoint_id)
            assert all(grant.leg.endpoint_id != c.endpoint_id
                or grant in before_controllers.document_grants
                for grant in session.controllers.document_grants)
            assert runtime.calls.resource_for(session.call_id, document_resource) is before_document
            assert runtime.calls.resource_for(session.call_id, playback_resource) is before_playback
            if failure == "other_winner":
                assert gate.adoption.result() is winner and winner.current
                await native_until(lambda: losing_document.owner.released.is_set()
                    and failed_preparations[0].leg.closed)
                assert winner.leg is find_document_participant(session, b.endpoint_id)
                assert runtime.calls.resource_for(session.call_id, "relay").connected
                await exchange_pcm(group.audio.socket, callee.socket, 67)
            if failure == "concurrent_member":
                assert session.legs[d_leg.leg_id] is d_leg
                assert any(resource is d_claim for resource in session.resources)
                assert runtime.runtime.endpoints.require(d.endpoint_id).active_call_id == session.call_id
                assert session.controllers.endpoint_user_ids.get(d.endpoint_id) == d_user
                assert payload in gate.offers.legs
                await extra.pop().close(LegCloseMode.CLOSE)
            if failure != "other_winner":
                assert not route.future.done() and gate.accepting
                callee = await answer_call(runtime, session, b, group.documents[b.endpoint_id],
                    group.context, group.tasks, accept_video=False)
                adoption = gate.adoption.result()
                assert adoption.current and adoption.leg is find_document_participant(session, b.endpoint_id)
                assert runtime.calls.resource_for(session.call_id, "relay").connected
                await exchange_pcm(group.audio.socket, callee.socket, 91)
        finally:
            release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            for candidate in extra:
                await candidate.close(LegCloseMode.CLOSE)
            unsubscribe()
            unsubscribe_state()
            unsubscribe_committed()


@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize(
    "ending", ["negative", "timeout", "caller_cancel", "source_terminated", "normal"]
)
async def test_failed_confirmation_keeps_answerers_and_allows_retry(
    hass, mixed, ending
):
    from custom_components.voip_stack.pbx.call.causes import TerminalReason
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent

    async with reference_group(mixed=mixed) as group:
        session, route, gate = group.session, group.route, group.dial
        closed, commits = group.closes, group.commits
        task = group.start(overall_timeout=0.5, step_timeout=0.03)
        if ending == "normal":
            group.answer_document()
            result, _ = await task
            assert result.winner.candidate_id == group.browser.candidate_id
            assert len(commits) == 1
            group.assert_connection(group.browser)
            return
        ticket = gate.submit("picker")
        assert await asyncio.wait_for(asyncio.shield(ticket.selected), 0.2)
        assert not closed and not route.done() and not commits
        if ending == "caller_cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not ticket.accepted and not commits
            return
        if ending == "source_terminated":
            await session.terminate(TerminationIntent(TerminalReason.CANCELLED))
            result, _ = await asyncio.wait_for(task, 0.2)
            assert (
                result.outcome.disposition is DialDisposition.CANCELLED and not commits
            )
            return
        if ending == "timeout":
            # The preparation owner reports its timeout before the fork's
            # overall deadline; confirmation must not retire other answers.
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.02):
                    await asyncio.Future()
            ticket.finish(False)
        if ending == "negative":
            ticket.finish(False)
        await until(lambda: ticket.committed.done())
        assert not ticket.accepted and not route.done() and not closed
        next_ticket = gate.submit("second-picker")
        assert await asyncio.wait_for(asyncio.shield(next_ticket.selected), 0.2)
        payload = group.external_payload("second-picker")
        next_ticket.payload = payload
        next_ticket.finish(True)
        result, _ = await task
        assert next_ticket.accepted and result.winner.candidate_id == "external:pickup"
        assert len(commits) == 1
        group.assert_connection(payload)


@pytest.mark.parametrize("strategy", [ForkStrategy.PARALLEL, ForkStrategy.SEQUENTIAL])
async def test_media_candidate_confirmation_precedes_loser_cleanup(strategy):
    from custom_components.voip_stack.pbx.dial.dial_fork import (
        DialCandidate,
        DialOutcome,
        DialForkController,
    )

    session = CallSession("confirm", 1)
    closed = []

    async def answer():
        return DialOutcome(DialDisposition.ANSWERED)

    async def close(mode):
        closed.append(mode)

    async def reject():
        assert not closed
        return False

    candidates = [
        DialCandidate("first", answer, close, confirm=reject),
        DialCandidate("second", answer, close, order=1),
    ]
    result = await DialForkController(session, candidates, strategy=strategy, step_timeout=.1).run(
        lambda *_: True
    )
    assert result.winner.candidate_id == "second"


async def test_browser_only_group_obeys_overall_deadline(hass):
    async with reference_group(call_id="timeout") as group:
        task = group.start(overall_timeout=0.03)
        await until(lambda: len(group.clock.pending) >= 2)
        assert {timer.when for timer in group.clock.pending} == {0.03}
        group.clock.advance(0.03)
        result, gate = await task
        assert result.outcome.disposition is DialDisposition.TIMEOUT
        assert gate.closed and group.route.cancelled()
        assert not group.commits, "deadline cannot commit a winner"
        assert not gate.adoptions and not gate.operation.current
        assert group.browser_driver.port.attachment is None
        assert group.source.port.attachment is None


async def test_browser_answer_ready_before_confirmation_deadline_is_not_discarded(hass):
    async with reference_group(call_id="ready-answer") as group:
        task = group.start(overall_timeout=0.05)
        ticket = group.dial.submit("picker")
        assert await asyncio.shield(ticket.selected)
        group.clock.advance(0.04)
        group.answer_document()
        await group.prepared_audio.wait()
        await until(lambda: group.dial.adoption.done())
        group.clock.advance(0.01)
        result, _ = await task
        assert (
            result.winner is not None
            and result.winner.candidate_id == group.browser.candidate_id
        )
        assert not ticket.accepted
        assert len(group.commits) == 1
        group.assert_connection(group.browser)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("strategy", [ForkStrategy.PARALLEL, ForkStrategy.SEQUENTIAL])
@pytest.mark.parametrize("composition,ordinary_answers", [("mixed", True), ("mixed", False), ("browser", False)])
@pytest.mark.parametrize("action", ["forward", "bridge", "cancel"])
@pytest.mark.parametrize("failure", ["rejected", "deadline"])
async def test_ready_route_control_precedes_answer_after_failed_pickup(
    trunks, strategy, composition, ordinary_answers, action, failure, monkeypatch, hass_admin_user
):
    from dataclasses import replace
    from custom_components.voip_stack.ha.composition.routing import forward_group
    from custom_components.voip_stack.core.media.ports import RtpPortLease
    from custom_components.voip_stack.ha.sip import pickup as incoming_pickup
    from custom_components.voip_stack.core import sdp, sip
    from custom_components.voip_stack.pbx.call.causes import TerminalReason
    from custom_components.voip_stack.pbx.call.phases import SessionPhase
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent
    from custom_components.voip_stack.drivers.sip.sip_listener import SipInvite
    from tests.support.virtual_clock import VirtualClock

    runtime = trunks
    clock = VirtualClock()
    results, released_leases = [], []
    control_ready = {}
    native_run = forward_group.run_pickup_fork
    native_release = RtpPortLease.release

    async def observe_fork(session, *args, **kwargs):
        owner = session.artifacts.dial_attempt
        candidates = args[0]
        control, = (candidate for candidate in candidates if candidate.control)
        ready = control_ready[owner] = asyncio.get_running_loop().create_future()

        async def observe_control():
            outcome = await control.dial()
            ready.set_result(asyncio.current_task())
            return outcome

        candidates[candidates.index(control)] = replace(control, dial=observe_control)
        result = await native_run(session, *args, **kwargs)
        results.append((owner, result[0]))
        return result

    def observe_release(lease):
        was_released = lease.released
        native_release(lease)
        if not was_released:
            released_leases.append(lease)

    monkeypatch.setattr(forward_group, "run_pickup_fork", observe_fork)
    monkeypatch.setattr(RtpPortLease, "release", observe_release)
    async with prepare_browser_group(runtime, hass_admin_user, strategy=strategy,
            mixed=composition == "mixed", clock=clock,
            overall_timeout=.1 if failure == "deadline" else 1) as group:
        session, route, dial = group.session, group.route, group.dial
        dial_resource = next(resource for resource in session.resources if resource.value is dial)
        a, _b, picker = group.endpoints
        source = find_document_participant(session, group.source.endpoint_id)
        source_identity = source, source.driver, source.media, document_audio_port(source)
        branch_task = next(task for task in asyncio.all_tasks()
            if task.get_name() == "voip-dial-fork-branches")
        attempt = next((item for item in dial.attempts if item.endpoint_id == "bedroom0"), None)
        closes, terminations = [], []
        if composition == "mixed":
            assert attempt is not None
            client, ports = attempt.client, attempt.ports
            leases = tuple(ports._leases)
            sockets = list(ports._audio_sockets or ())
            for stream in runtime.runtime.media_streams.snapshot().values():
                if stream.local_port in ports.ports:
                    sockets.extend(sock for sock in (stream.rtp_socket, stream.rtcp_socket)
                        if sock is not None and sock not in sockets)
            assert sockets and all(sock.fileno() >= 0 for sock in sockets)
            native_close, native_terminate = client.close, client.terminate
            async def close(*args, **kwargs):
                closes.append(True)
                return await native_close(*args, **kwargs)
            async def terminate(*args, **kwargs):
                terminations.append(True)
                return await native_terminate(*args, **kwargs)
            monkeypatch.setattr(client, "close", close)
            monkeypatch.setattr(client, "terminate", terminate)
        else:
            assert attempt is None and not dial.attempts
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as peer:
            peer.bind(("127.0.0.1", 0))
            peer.setblocking(False)
            audio = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
            port = peer.getsockname()[1]
            incoming = SipInvite(source_host="127.0.0.1", source_port=5060,
                request_uri=sip.SipUri("pickup", "127.0.0.1", 5060),
                caller_uri=sip.SipUri(picker.endpoint_id, "127.0.0.1", 5060),
                target="pickup", caller=picker.name, call_id="native-picker-wire", cseq="1 INVITE",
                remote_sdp=sdp.build_answer_directional("127.0.0.1", "127.0.0.1", port, audio, audio,
                    recv_formats=(audio,), send_formats=(audio,)).encode(),
                send_format=audio, recv_format=audio, recv_formats=(audio,), send_formats=(audio,),
                remote_rtp_host="127.0.0.1", remote_rtp_port=port,
                identified_source_endpoint_id=picker.endpoint_id)
            prepared = await incoming_pickup.prepare_incoming_pickup(runtime.hass, session,
                incoming, "127.0.0.1", target_endpoint=a)
            assert prepared.status == 200 and prepared.commit is not None and prepared.rollback is not None
            assert prepared.media_contract is incoming and prepared.validate is not None
            prepared.validate()
            pending = session.legs[incoming.call_id]
            assert pending.driver is not None and pending.endpoint_id == picker.endpoint_id
            assert incoming.call_id not in runtime.calls.leg_index
            assert pending.selection == find_document_participant(session, a.endpoint_id).selection.redirected(
                picker.endpoint_id)
            ticket = dial.current
            assert ticket is not None and await asyncio.shield(ticket.selected)
            assert not ticket.committed.done() and not dial.adoptions
            try:
                selection = DestinationSelection("bedroom1" if action != "cancel" else "")
                terminal = TerminationIntent(TerminalReason.CANCELLED) if action == "cancel" else None
                set_pending_route_decision(runtime.hass, {
                    "call_id": session.call_id, "action": action,
                    "destination": selection.destination,
                    "endpoint_id": group.source.endpoint_id,
                }, selection=selection, termination_intent=terminal)
                await native_until(control_ready[dial].done)
                control_task = control_ready[dial].result()
                assert isinstance(route.future.result(), RouteChoice)
                assert route.future.result().action == action
                assert route.future.result().selection is selection
                assert route.future.result().termination_intent is terminal
                expected = DialDisposition.SOURCE_CANCELLED if action == "cancel" else DialDisposition.REROUTE
                assert control_task.result().disposition is expected
                with pytest.raises(ServiceValidationError):
                    prepared.validate()
                if ordinary_answers:
                    # The peer really sends its delayed 200 after route control
                    # became ready. It still owes ACK/BYE despite losing adoption.
                    runtime.phones[0].answer()
                    await native_until(lambda: runtime.phones[0].bye.is_set()
                        and any(request.method == "ACK" for request in runtime.phones[0].requests))
                    assert runtime.phones[0].answered.is_set() and client.last_sip_status_code == 200
                    assert not dial.adoptions
                if failure == "rejected":
                    await prepared.rollback()
                else:
                    clock.advance(.1)
                await native_until(lambda: any(owner is dial for owner, _result in results))
                result = next(result for owner, result in results if owner is dial)
                assert result.outcome.disposition is expected, (
                    "accepted route control must precede the prepared SIP winner")
                assert result.winner is None and not ticket.accepted and not dial.adoptions
                assert dial.adoption.done() and dial.adoption.result() is None
                await prepared.rollback()
                assert dial.closed and not dial.routing_current
                if expected is DialDisposition.REROUTE:
                    # Route admission revokes this Dial before its exact
                    # physical owners drain. Join that captured receipt,
                    # never a successor's task found under a reused name.
                    assert result.retirement is not None
                    assert result.retirement is dial.route_retirement
                    await result.retirement.wait()
                else:
                    assert result.retirement is None
                if session.live:
                    assert incoming.call_id not in session.legs
                assert incoming.call_id not in runtime.calls.leg_index
                assert pending.closed
                if session.live:
                    assert session.legs[source.leg_id] is source
                    assert (source, source.driver, source.media, document_audio_port(source)) == source_identity
                if attempt is not None:
                    assert closes
                    if ordinary_answers:
                        assert len(terminations) == len(closes) == 1
                        assert sum(request.method == "BYE" for request in runtime.phones[0].requests) == 1
                    assert ports.released
                    for lease in leases:
                        assert lease.released and sum(item is lease for item in released_leases) == 1
                    assert all(sock.fileno() == -1 for sock in sockets)
                assert branch_task.done() and control_task.done()
                assert not any(task.get_name().startswith("voip-fork-confirm")
                    for task in asyncio.all_tasks() if not task.done())
            finally:
                await prepared.rollback()
    # The operation-scoped Dial keeps its inert receipt/cleanup resource until
    # the Call owner drains; it has no answer authority after the fork closes.
    assert runtime.calls.get_session(session.call_id) is None
    assert session.phase is SessionPhase.TERMINATED
    termination = await session.terminate(TerminationIntent(
        TerminalReason.LOCAL_HANGUP, detail="test_cleanup"))
    assert termination.closed_resources.count(dial_resource.name) == 1
    assert not termination.errors
    if incoming.call_id in session.legs:
        assert termination.closed_legs.count(incoming.call_id) == 1
        assert session.legs[incoming.call_id] is pending and pending.closed
    assert dial_resource._close_task is not None and dial_resource._close_task.done()
    assert not dial_resource._close_task.cancelled()
    assert dial_resource._close_task.exception() is None
    assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
    assert not runtime.runtime.rtp_port_pool.snapshot().lease_counts
    assert not any(task.get_name().startswith(("voip-dial-fork", "voip-fork-confirm"))
        for task in asyncio.all_tasks() if not task.done())


@pytest.mark.parametrize("ending", ["cancel_task", "terminate", "normal"])
async def test_prepared_sip_branch_is_owned_during_external_confirmation(ending):
    from custom_components.voip_stack.pbx.dial.dial_fork import DialForkController, DialCandidate, DialOutcome
    from custom_components.voip_stack.pbx.dial.answer_gate import ForkAnswerGate
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent
    session = CallSession("prepared", 1)
    ready = asyncio.Event()
    closed = []
    async def dial():
        await ready.wait()
        return DialOutcome(DialDisposition.ANSWERED)
    async def close(mode):
        closed.append(mode)
    gate = ForkAnswerGate()
    commits = []
    task = asyncio.create_task(DialForkController(session, [
        DialCandidate("sip:ordinary", dial, close),
        DialCandidate("external", gate.dial, gate.reject, control=True, confirm=gate.confirm),
    ]).run(lambda candidate, _: commits.append(candidate.candidate_id) or True))
    try:
        ticket = gate.submit("picker")
        assert await asyncio.shield(ticket.selected)
        branch_task = next(t for t in asyncio.all_tasks() if t.get_name() == "voip-dial-fork-branches")
        ready.set()
        await until(branch_task.done)
        if ending == "cancel_task":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif ending == "terminate":
            await session.terminate(legacy_intent_from(TerminationIntent, "cancelled"))
            result = await task
            assert result.outcome.disposition is DialDisposition.CANCELLED
        else:
            ticket.finish(False)
            result = await asyncio.wait_for(task, .5)
            assert result.winner.candidate_id == "sip:ordinary"
        assert commits == (["sip:ordinary"] if ending == "normal" else [])
        assert len(closed) == (0 if ending == "normal" else 1)
        assert not ticket.accepted
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await gate.close()
