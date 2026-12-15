"""Additional registration offers inside a redirected subscriber's active step."""

import asyncio
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from custom_components.voip_stack.apps.queue.ticket import QueueOfferObserver
from custom_components.voip_stack.core.sip import parse_sip_uri
from custom_components.voip_stack.core.sip_gruu import GruuTokens
from custom_components.voip_stack.drivers.sip.outbound_attempts import OutboundLeg
from custom_components.voip_stack.ha.composition.routing.group_candidates import (
    GroupCandidates,
)
from custom_components.voip_stack.ha.composition.routing.live_account import (
    RedirectOffers,
    async_prepare_live_leg,
    live_account_contacts,
    redirect_instance_entry,
)
from custom_components.voip_stack.pbx.call.session import CallSession
from custom_components.voip_stack.pbx.dial.dial_attempt import DialAttempt
from custom_components.voip_stack.pbx.dial.offers import (
    DialCandidate,
    DialDisposition,
    DialOutcome,
)
from custom_components.voip_stack.pbx.plan.dial_plan import RingPolicy

from .support.live_account import LiveAccountFixture


class RedirectDial:
    """Observe the outer admission boundary without setting up a media session."""

    extend = DialAttempt.extend
    extension_candidate = DialAttempt.extension_candidate
    accepting = True

    def __init__(self, session):
        self.session = session
        self.committed = None

    def has_claim(self, identity):
        return identity == "phone"

    def owns_adoption(self, payload):
        return self.committed is not None and self.committed is payload

    async def offer(self, candidate, payload):
        if (await candidate.dial()).answered:
            self.committed = payload
            return object()
        return None


class RedirectContactTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fixture = self.fixture = LiveAccountFixture()
        group = self.group = fixture.group
        group.session = fixture.claim.session = CallSession("call", 1)
        group.dial_attempt = RedirectDial(group.session)
        group.generation = 1
        group.route_future = asyncio.get_running_loop().create_future()
        group.operation.pickup_claim = None
        group.operation.registry = SimpleNamespace(is_generation_current=lambda *_: True)
        group.operation.queue_offer = SimpleNamespace(owns_reservation=lambda key: key == "agent")
        self.browser = replace(fixture.browser, tier=2)
        self.redirect = RedirectOffers(
            GroupCandidates(browser_legs=[self.browser], claims={"phone": fixture.claim}),
            RingPolicy(), "agent", {2: 0},
        )
        group.candidates = GroupCandidates()
        self.candidate = DialCandidate(self.browser.candidate_id, asyncio.Event().wait, AsyncMock(),
                                       tier=2, endpoint_id="phone")
        self.payloads = {self.browser.candidate_id: self.browser}

    def add_contact(self, leg):
        self.redirect.candidates.attempts.append(leg)
        self.payloads[leg.candidate_id] = leg
        return DialCandidate(leg.candidate_id, AsyncMock(return_value=DialOutcome(DialDisposition.ANSWERED)),
                             AsyncMock(), endpoint_id=leg.endpoint_id, tier=leg.tier)

    async def test_queue_reservation_revoked_before_redirect_invite(self):
        ticket = SimpleNamespace(closed=False)
        coordinator = SimpleNamespace(reservations={"agent": ticket})
        self.group.operation.queue_offer = QueueOfferObserver(coordinator, ticket)
        live = live_account_contacts(self.group, self.add_contact, lambda: self.fixture.registrar,
                                     redirect=self.redirect)
        addition, = await live.refresh((self.candidate,))
        self.assertTrue(addition.admit())
        coordinator.reservations.clear()
        self.assertIs((await addition.candidate.dial()).disposition, DialDisposition.CANCELLED)
        self.assertIsNone(self.group.dial_attempt.committed)

    async def test_redirect_gruu_limits_initial_and_late_contacts_to_one_instance(self):
        registrar = self.fixture.registrar
        registrar._gruu_tokens = GruuTokens()
        binding = self.fixture.binding
        binding.instance_id, binding.gruu_epoch = "mobile", "epoch"
        other = registrar.registrations["other"] = replace(
            binding, instance_id="other", contact_uri="sip:desk@192.0.2.2:5555", source_port=5555,
        )
        entries = [self.fixture.row]
        aor = parse_sip_uri("sip:desk@192.0.2.1:5060")
        for token in registrar._gruu_tokens.issue(aor, binding.instance_id, binding.gruu_epoch):
            uri = parse_sip_uri(token)
            entry = redirect_instance_entry(registrar, uri, entries)
            self.assertEqual([lease.uri for lease in entry.contact_leases], [binding.contact_uri])
            self.redirect.instance_targets[self.candidate.candidate_id] = uri
            self.assertIsNone(await async_prepare_live_leg(group=self.group, endpoint_id="phone",
                binding=other, active=(self.candidate,), registrar=registrar, redirect=self.redirect))
        unknown = parse_sip_uri("sip:desk@192.0.2.1:5060;gr=unknown")
        self.assertIsNone(redirect_instance_entry(registrar, unknown, entries))

    async def test_parallel_redirect_gruus_keep_their_own_replacement_address(self):
        registrar = self.fixture.registrar
        registrar._gruu_tokens = GruuTokens()
        aor = parse_sip_uri("sip:desk@192.0.2.1:5060")
        self.redirect.candidates.browser_legs.clear()
        active = []
        for i, device in enumerate(("mobile", "other")):
            uri = parse_sip_uri(registrar._gruu_tokens.issue(aor, device, "epoch")[1])
            self.redirect.instance_targets[device] = uri
            self.redirect.candidates.attempts.append(OutboundLeg(
                member="desk", endpoint_id="phone", candidate_id=device, tier=2,
                uri=parse_sip_uri(f"sip:desk@192.0.2.2:{6000 + i}"), client=Mock(), ports=Mock(released=False)))
            active.append(replace(self.candidate, candidate_id=device))
        binding = self.fixture.binding
        binding.instance_id, binding.gruu_epoch = "other", "epoch"
        live = live_account_contacts(self.group, self.add_contact, lambda: registrar, redirect=self.redirect)
        self.assertEqual(await live.refresh((active[0],)), [])
        addition, = await live.refresh(tuple(active))
        self.assertTrue(addition.admit())
        self.assertEqual(self.redirect.instance_targets[addition.candidate.candidate_id],
                         self.redirect.instance_targets["other"])
        binding.gruu_epoch = "expired"
        self.assertIs((await addition.candidate.dial()).disposition, DialDisposition.CANCELLED)

    async def test_redirect_registration_requires_original_reservation_and_target_priority(self):
        live = live_account_contacts(self.group, self.add_contact, lambda: self.fixture.registrar,
                                     redirect=self.redirect)
        self.fixture.registrar.registrations["other"] = replace(
            self.fixture.binding, contact_uri="sip:desk@192.0.2.2:5555", source_port=5555, q=1.0,
        )
        self.fixture.binding.q = 0.3
        leg = await async_prepare_live_leg(group=self.group, endpoint_id="phone",
            binding=self.fixture.binding, active=(self.candidate,), registrar=self.fixture.registrar,
            redirect=self.redirect)
        self.assertIsNone(leg)
        self.group.operation.queue_offer.owns_reservation = lambda _key: False
        self.assertEqual(await live.refresh((self.candidate,)), [])
        self.fixture.prepare.assert_not_called()

    async def test_closed_redirecting_leg_cannot_ring_again_without_a_live_sibling(self):
        leg = OutboundLeg(member="desk", endpoint_id="phone", candidate_id="old",
                          uri=parse_sip_uri("sip:desk@192.0.2.2:5060"), client=Mock(), ports=Mock(released=True))
        self.group.candidates = GroupCandidates(attempts=[leg], claims={"phone": self.fixture.claim})
        self.fixture.active = (leg,)
        self.assertIsNone(await self.fixture.prepare_live())
        self.group.candidates.browser_legs.append(self.browser)
        self.fixture.active = (leg, self.browser)
        self.assertIsNotNone(await self.fixture.prepare_live())

    async def test_moving_a_redirecting_phone_does_not_cancel_its_child_fork(self):
        registrar = self.fixture.registrar
        original = self.fixture.binding
        original.outbound, original.instance_id, original.reg_id = True, "device", 1
        leg = OutboundLeg(member="desk", endpoint_id="phone", candidate_id="old", tier=2,
                          uri=parse_sip_uri(original.contact_uri), client=Mock(), ports=Mock(released=False))
        self.redirect.candidates.attempts.append(leg)
        dial = self.group.dial_attempt
        connected, replacement, answer = asyncio.Event(), asyncio.Event(), asyncio.Event()
        child = object()
        completed = asyncio.Event()

        async def target():
            connected.set()
            await answer.wait()
            return DialOutcome(DialDisposition.ANSWERED)

        async def follow():
            leg.client.last_sip_status_code = 302
            leg.ports.released = True
            target_leg = DialCandidate("target", target, AsyncMock(), endpoint_id="second")
            await dial.extend([target_leg], {"target": child}, step_timeout=1)
            completed.set()
            return DialOutcome(DialDisposition.CANCELLED)

        async def ring():
            replacement.set()
            await asyncio.Event().wait()

        def add_contact(added):
            return replace(self.add_contact(added), dial=ring)

        live = live_account_contacts(self.group, add_contact, lambda: registrar, redirect=self.redirect)
        old = replace(self.candidate, candidate_id="old", dial=follow)
        self.payloads["old"] = leg
        task = asyncio.create_task(dial.extend([old, self.candidate], self.payloads, live=live, step_timeout=1))
        try:
            async with asyncio.timeout(2):
                await connected.wait()
                registrar.registrations["desk"] = replace(
                    original, source_port=6002, contact_uri="sip:desk@192.0.2.2:6002")
                registrar._contacts_changed({"desk"})
                await replacement.wait()
                answer.set()
                await completed.wait()
            self.assertIs(dial.committed, child)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
