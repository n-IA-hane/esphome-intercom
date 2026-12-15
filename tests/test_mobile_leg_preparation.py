"""Exercise late SIP contact preparation under a live account claim."""

import asyncio
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from custom_components.voip_stack.core.sip import parse_sip_uri
from custom_components.voip_stack.drivers.sip.outbound_attempts import OutboundLeg
from custom_components.voip_stack.ha.composition.routing import live_account as routing

from .support.live_account import LiveAccountFixture


class LivePreparationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.fixture = LiveAccountFixture()

    async def test_first_registration_during_document_offer_uses_authenticated_flow(self):
        leg = await self.fixture.prepare_live()
        self.assertIs(leg.claim_receipt, self.fixture.claim)
        self.assertEqual(str(leg.uri), self.fixture.binding.contact_uri)
        self.assertEqual(leg.order, self.fixture.browser.order)
        self.assertEqual(self.fixture.group.candidates.browser_legs, [self.fixture.browser])
        args = self.fixture.prepare.call_args.kwargs
        self.assertEqual(args["source_call_id"], "call")
        self.assertIs(args["source_capabilities"], self.fixture.group.operation.source.media_capabilities)
        self.assertEqual(args["peer_user_agent_override"], "Mobile")
        self.assertEqual(args["roster_entry_override"].sip_contacts.primary.lease.generation,
                         self.fixture.binding.capability_generation)
        self.assertNotEqual(leg.candidate_id, (await self.fixture.prepare_live()).candidate_id)

    async def test_sip_only_offer_uses_the_original_dialog_candidate_id(self):
        old = OutboundLeg(
            member="desk", endpoint_id="phone", uri=parse_sip_uri("sip:desk@192.0.2.2:5060"),
            client=SimpleNamespace(dialog_ids=SimpleNamespace(call_id="old-dialog")), ports=Mock(released=False),
        )
        self.fixture.group.candidates.browser_legs.clear()
        self.fixture.group.candidates.attempts.append(old)
        self.fixture.active = (SimpleNamespace(endpoint_id="phone", candidate_id="sip:old-dialog"),)
        leg = await self.fixture.prepare_live()
        self.assertIsNot(leg, old)
        self.assertEqual(str(leg.uri), self.fixture.binding.contact_uri)
        self.assertEqual(self.fixture.group.candidates.attempts, [old])

    async def test_unavailable_or_unclaimed_subscriber_never_allocates(self):
        self.fixture.claim.current = False
        self.assertIsNone(await self.fixture.prepare_live())
        self.fixture.claim.current = True
        self.fixture.endpoint.dnd = True
        self.assertIsNone(await self.fixture.prepare_live())
        self.fixture.endpoint.dnd = False
        self.fixture.group.entry = self.fixture.row.without_sip_contacts()
        self.assertIsNone(await self.fixture.prepare_live())
        self.fixture.group.entry = self.fixture.row
        self.fixture.active = (replace(self.fixture.browser, endpoint_id="different"),)
        self.assertIsNone(await self.fixture.prepare_live())
        self.fixture.active = (self.fixture.browser,)
        self.fixture.group.candidates.attempts = [object()] * routing.MAX_GROUP_ATTEMPTS
        self.assertIsNone(await self.fixture.prepare_live())
        self.fixture.prepare.assert_not_called()

    async def test_gruu_and_stale_binding_do_not_expand_to_other_devices(self):
        self.fixture.invite.request_uri = parse_sip_uri("sip:desk@example.org;gr=unknown")
        self.assertIsNone(await self.fixture.prepare_live())
        self.fixture.invite.request_uri = parse_sip_uri("sip:desk@example.org")
        self.fixture.registrar.registrations.clear()
        self.assertIsNone(await self.fixture.prepare_live())
        self.fixture.prepare.assert_not_called()

    async def test_lower_priority_contact_waits_for_matching_tier(self):
        self.fixture.binding.q = 0.3
        self.fixture.registrar.registrations["preferred"] = replace(
            self.fixture.binding, contact_uri="sip:desk@192.0.2.2:5555", source_port=5555, q=1.0,
        )
        self.assertIsNone(await self.fixture.prepare_live())
        self.fixture.prepare.assert_not_called()
        self.fixture.active = (replace(self.fixture.browser, tier=1),)
        self.fixture.group.candidates.browser_legs = list(self.fixture.active)
        self.assertEqual((await self.fixture.prepare_live()).tier, 1)

    async def test_rejected_or_cancelled_preparation_closes_only_new_leg(self):
        with patch.object(routing, "async_close_outbound_leg", new_callable=AsyncMock) as close:
            self.fixture.validate.return_value = False
            self.assertIsNone(await self.fixture.prepare_live())
            close.assert_awaited_once_with(self.fixture.validate.call_args.args[0])
            close.reset_mock()
            self.fixture.validate.side_effect = asyncio.CancelledError
            with self.assertRaises(asyncio.CancelledError):
                await self.fixture.prepare_live()
            close.assert_awaited_once_with(self.fixture.validate.call_args.args[0])
        self.assertTrue(self.fixture.claim.current)
        self.assertEqual(self.fixture.group.candidates.attempts, [])

    async def test_registration_replaced_during_validation(self):
        async def change(_leg):
            self.fixture.registrar.registrations.clear()
            return True

        self.fixture.validate.side_effect = change
        with patch.object(routing, "async_close_outbound_leg", new_callable=AsyncMock) as close:
            self.assertIsNone(await self.fixture.prepare_live())
            close.assert_awaited_once_with(self.fixture.validate.call_args.args[0])
