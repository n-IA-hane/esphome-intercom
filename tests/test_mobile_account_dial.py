"""An authenticated mobile destination joins an existing call without a browser."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from custom_components.voip_stack.apps.queue.ticket import QueueOfferObserver
from custom_components.voip_stack.core.sip import parse_sip_uri
from custom_components.voip_stack.drivers.sip.outbound_attempts import OutboundLeg
from custom_components.voip_stack.ha.composition.routing.live_account import (
    live_account_contacts,
)
from custom_components.voip_stack.ha.composition.routing.ring_group_fork import (
    build_ring_group_fork,
)
from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.pending_route import PendingRoute
from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.dial.offers import LegCloseMode
from custom_components.voip_stack.pbx.dial.pickup_fork import run_pickup_fork
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry

from .support.live_account import LiveAccountFixture
from .support.reference_driver import BackendFactory, PortDriver, prepare_connection


class MobileAccountTest(unittest.IsolatedAsyncioTestCase):
    async def test_changed_port_can_answer_after_original_contact_expires(self):
        fixture = LiveAccountFixture()
        group = fixture.group
        registrar = fixture.registrar
        registrar.registrations.clear()
        group.candidates.browser_legs.clear()
        registry = group.operation.registry = CallRegistry(allow_dark_sessions=True)
        endpoints = EndpointRegistry()
        registry.bind_endpoint_registry(endpoints)
        registry.connection_factory = BackendFactory()
        session = group.session = registry.upsert("call", state="ringing")
        group.generation = session.generation
        group.operation.queue_offer = None
        group.operation.pickup_claim = None

        def port(identity, role):
            endpoints.register(PhoneEndpoint(identity, identity, kind="browser"))
            self.assertTrue(registry.claim_endpoint("call", identity,
                            role="source" if role == "caller" else "group_candidate"))
            leg = registry.add_leg("call", "port:" + identity, kind=LegKind.SIP,
                                   role=role, endpoint_id=identity, state="ringing")
            driver = leg.bind_driver(PortDriver(registry, session, leg))
            registry.attach_leg_media("call", leg.leg_id, "audio", driver.port)
            return driver

        source, target = port("caller", "caller"), port("phone", "callee")
        claim = group.candidates.claims["phone"] = registry.endpoint_claim_receipt("call", "phone")
        route = group.route_future = asyncio.get_running_loop().create_future()
        PendingRoute(future=route).publish(registry, "call")
        started, expire, ready, answer = (asyncio.Event() for _ in range(4))
        expired = asyncio.Event()
        sent, closed = [], []

        def observe(leg, outcome):
            if leg.candidate_id == "old":
                expired.set()

        class Client:
            dialog = None
            last_sip_status_code = 0

            async def invite(self, **kwargs):
                sent.append(kwargs["remote_sip_port"])
                if len(sent) == 1:
                    started.set()
                    await expire.wait()
                    return "timeout"
                ready.set()
                await answer.wait()
                self.dialog = object()
                self.last_sip_status_code = 200
                return "in_call"

            def request_cancel(self):
                pass

        def new_leg(**kwargs):
            leg = fixture.leg(**kwargs)
            leg.client = Client()
            leg.ports.released = False
            return leg

        fixture.prepare.side_effect = new_leg
        old = OutboundLeg(member="desk", endpoint_id="phone", candidate_id="old",
                          uri=parse_sip_uri("sip:desk@192.0.2.2:5062"), client=Client(),
                          ports=Mock(released=False))
        group.candidates.attempts.append(old)

        def bind(add):
            group.live = live_account_contacts(group, add, lambda: registrar)

        async def close(leg, mode):
            closed.append(leg.candidate_id)

        async def adopt(payload):
            prepared = await prepare_connection(session, source, target)
            prepared.commit(publish=lambda _: dial.adopt(payload, target.leg))
            await prepared.complete()

        group.adopt_winner = adopt
        candidates, payloads, dial = build_ring_group_fork(
            sip_port=5060, session=session, route_future=route, document_current=None,
            prepare_browser=None, browser_legs=[], attempts=group.candidates.attempts,
            preflight_failures=[], claims=(claim,), on_leg_close=close, on_leg_outcome=observe, bind_live_sip=bind)
        group.dial_attempt = dial
        task = asyncio.create_task(run_pickup_fork(session, candidates, payloads, invite=fixture.invite,
                                   adopt_winner=adopt, commit_winner=lambda *_: True, live=group.live))
        try:
            async with asyncio.timeout(3):
                await started.wait()
                # A contact withdrawn before admission never became a pending queue attempt.
                registrar.registrations["desk"] = fixture.binding
                rejected, = await group.live.refresh(tuple(candidates))
                registrar.registrations.clear()
                self.assertFalse(rejected.admit())
                self.assertEqual(group.candidates.attempts, [old])
                self.assertNotIn(rejected.candidate.candidate_id, payloads)
                self.assertFalse(closed)
                await rejected.candidate.close(LegCloseMode.CANCEL_OR_BYE)
                registrar.registrations["desk"] = fixture.binding
                registrar._contacts_changed({"desk"})
                await ready.wait()
                expire.set()
                await expired.wait()
                answer.set()
                result, owner = await task
            self.assertEqual(sent, [5062, 5678])
            self.assertIs(payloads[result.winner.candidate_id], group.candidates.attempts[-1])
            self.assertIs(owner.adoption.result().payload, group.candidates.attempts[-1])
            self.assertEqual(closed, [rejected.candidate.candidate_id, "old"])
            self.assertFalse(registrar._contact_observers)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            cleanup = await session.terminate(TerminationIntent(TerminalReason.CANCELLED))
            self.assertFalse(cleanup.errors)

    async def test_queue_reservation_must_belong_to_same_ticket(self):
        ticket = SimpleNamespace(closed=False)
        coordinator = SimpleNamespace(reservations={"phone": ticket})
        observer = QueueOfferObserver(coordinator, ticket)
        self.assertTrue(observer.owns_reservation("phone"))
        coordinator.reservations["phone"] = SimpleNamespace(closed=False)
        self.assertFalse(observer.owns_reservation("phone"))
        coordinator.reservations["phone"] = ticket
        ticket.closed = True
        self.assertFalse(observer.owns_reservation("phone"))
