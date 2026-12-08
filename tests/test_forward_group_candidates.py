"""Behavioral tests for forwarded ring group candidate preparation."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from custom_components.voip_stack.ha.composition.routing import group_candidates as forward_candidates
from custom_components.voip_stack.pbx.account.browser_documents import BrowserDocuments
from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.drivers.ws.dial import BrowserLeg
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointAvailability, EndpointKind, PhoneEndpoint


class _Registry(CallRegistry):
    """Observe actual successful claims without implementing admission policy."""

    def __init__(self, endpoints: EndpointRegistry) -> None:
        super().__init__(allow_dark_sessions=True)
        self.bind_endpoint_registry(endpoints)
        self.claims: list[tuple[str, str, str]] = []

    def claim_endpoint(
        self,
        call_id: str,
        endpoint_id: str,
        *,
        role: str,
        adopt_transport: bool = False,
    ) -> bool:
        accepted = super().claim_endpoint(call_id, endpoint_id,
            role=role, adopt_transport=adopt_transport)
        if accepted:
            self.claims.append((call_id, endpoint_id, role))
        return accepted


class ForwardGroupCandidatesTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.endpoints = EndpointRegistry()
        self.registry = _Registry(self.endpoints)
        self.documents = BrowserDocuments()
        self.addCleanup(self.documents.close)
        self.addAsyncCleanup(self.registry.shutdown)

    def document(self, identity: str, *, dnd: bool = False) -> BrowserLeg:
        """Create one actual document contact and its observed account snapshot."""
        self.endpoints.register(PhoneEndpoint(identity, identity, EndpointKind.BROWSER,
            availability=EndpointAvailability.AVAILABLE, dnd=dnd))
        contact = self.documents.acquire(identity, f"document:{identity}", object(), "owner")
        return BrowserLeg(identity, identity, identity, f"device:{identity}",
            media_client_id=contact.document_id, presence_token=contact.token, presence_record=contact)

    async def test_unmapped_sip_contact_is_not_the_empty_source_identity(self):
        registry = self.registry
        result = forward_candidates.GroupCandidates()
        offer = SimpleNamespace(candidate_id="external", endpoint_id="", tier=0, order=0)
        prepared = []

        def prepare_outbound_leg(**kwargs):
            prepared.append(kwargs)
            return offer

        await forward_candidates.async_prepare_account_candidates(result,
            forward_candidates.GroupCandidateRuntime(registry, self.endpoints,
                lambda *_args: (), prepare_outbound_leg),
            call_id="conference-child", members=["External"], peers=[], roster_entries=[],
            local_name="Conference", ring_policy=SimpleNamespace(member_tiers={}))

        self.assertEqual(len(prepared), 1)
        self.assertEqual(prepared[0]["member"], "External")
        self.assertEqual(result.attempts, [offer])
        self.assertEqual(result.preflight_failures, [])
        self.assertEqual(registry.claims, [])

    async def test_source_socket_refusal_keeps_busy_cause_and_other_candidates(self):
        registry = self.registry
        result = forward_candidates.GroupCandidates()
        attempted = []

        def prepare_outbound_leg(*, member, **_kwargs):
            attempted.append(member)
            if member == "Loop":
                raise forward_candidates.PlanAdmissionError(forward_candidates.TerminalReason.BUSY,
                    "Same signaling socket")
            return SimpleNamespace(candidate_id="", order=-1)

        await forward_candidates.async_prepare_account_candidates(result,
            forward_candidates.GroupCandidateRuntime(registry, self.endpoints,
                lambda *_args: (), prepare_outbound_leg),
            call_id="source-call", members=["Loop", "Desk"], peers=[], roster_entries=[],
            local_name="Caller")

        self.assertEqual(attempted, ["Loop", "Desk"])
        self.assertEqual(len(result.attempts), 1)
        self.assertEqual(result.attempts[0].candidate_id, "forward:1")
        self.assertEqual(result.preflight_failures,
            [("preflight:sip:0:0:Loop:busy", "", forward_candidates.DialDisposition.BUSY, 0, 0)])
        self.assertEqual(registry.claims, [])

    async def _prepare(
        self,
        *,
        excluded_endpoint_ids: frozenset[str] = frozenset(),
        browser_legs: dict[str, object],
    ):
        registry = self.registry
        prepared: list[dict] = []

        def prepare_outbound_leg(**kwargs):
            prepared.append(dict(kwargs))
            return SimpleNamespace(candidate_id="", order=-1)

        result = forward_candidates.GroupCandidates()
        await forward_candidates.async_prepare_group_candidates(
            result,
            forward_candidates.GroupCandidateRuntime(
                registry=registry,
                endpoint_registry=self.endpoints,
                browser_legs_for_member=(
                    lambda member, _peers, _entries: ((browser_legs[member],) if member in browser_legs else ())
                ),
                prepare_outbound_leg=prepare_outbound_leg,
            ),
            call_id="source-call",
            invite=SimpleNamespace(
                call_id="source-call",
                caller="Caller",
                source_host="caller.local",
            ),
            members=["Browser", "Caller", "Desk"],
            peers=[],
            roster_entries=[],
            local_name="Caller",
            excluded_endpoint_ids=excluded_endpoint_ids,
        )
        return result, registry, prepared

    async def test_initial_selection_keeps_browser_and_sip_candidates(self) -> None:
        browser = self.document("browser")
        result, registry, prepared = await self._prepare(
            browser_legs={"Browser": browser},
        )

        self.assertEqual(result.browser_legs, [browser])
        self.assertEqual(
            registry.claims,
            [("source-call", "browser", "group_candidate")],
        )
        self.assertEqual([item["member"] for item in prepared], ["Desk"])
        self.assertEqual(result.attempts[0].candidate_id, "forward:2")
        self.assertEqual(result.attempts[0].order, 2)
        self.assertEqual(prepared[0]["local_rtp_port_index"], 1)
        self.assertIs(result.claims["browser"], registry.endpoint_claim_receipt("source-call", "browser"))
        self.assertTrue(result.claims["browser"].current)

    async def test_later_forward_excludes_only_the_previous_browser(self) -> None:
        browser = self.document("browser")
        result, registry, prepared = await self._prepare(
            excluded_endpoint_ids=frozenset({"browser"}),
            browser_legs={"Browser": browser},
        )

        self.assertEqual(result.browser_legs, [])
        self.assertEqual(registry.claims, [])
        self.assertEqual([item["member"] for item in prepared], ["Desk"])

    async def test_later_forward_can_ring_a_different_browser(self) -> None:
        browser = self.document("new-browser")
        result, registry, _prepared = await self._prepare(
            excluded_endpoint_ids=frozenset({"previous-browser"}),
            browser_legs={"Browser": browser},
        )
        self.assertEqual(result.browser_legs, [browser])
        self.assertEqual(registry.claims, [("source-call", "new-browser", "group_candidate")])

    async def test_blocked_and_busy_browser_candidates_are_excluded(self) -> None:
        blocked = self.document("blocked", dnd=True)
        busy = self.document("busy")
        registry = self.registry
        registry.claim_endpoint("other-call", "busy", role="source")
        registry.claims.clear()
        result = forward_candidates.GroupCandidates()

        await forward_candidates.async_prepare_group_candidates(
            result,
            forward_candidates.GroupCandidateRuntime(
                registry=registry,
                endpoint_registry=self.endpoints,
                browser_legs_for_member=(
                    lambda member, _peers, _entries: {"Blocked": (blocked,), "Busy": (busy,)}.get(member, ())
                ),
                prepare_outbound_leg=lambda **_kwargs: None,
            ),
            call_id="source-call",
            invite=SimpleNamespace(
                call_id="source-call",
                caller="Caller",
                source_host="caller.local",
            ),
            members=["Blocked", "Busy"],
            peers=[],
            roster_entries=[],
            local_name="Caller",
        )

        self.assertEqual(result.browser_legs, [])
        self.assertEqual(result.attempts, [])
        self.assertEqual(registry.claims, [])

    async def test_ring_policy_expands_contacts_and_closes_busy_leg(self) -> None:
        logical = PhoneEndpoint("logical", "Logical account", EndpointKind.SIP_ACCOUNT,
            availability=EndpointAvailability.AVAILABLE)
        first = SimpleNamespace(
            uri="sip:first@example.test",
            endpoint_id="first",
            user_agent="First",
            candidate_id="contact:first", roster_entry=None,
            tier=2,
            order=10,
        )
        second = SimpleNamespace(
            uri="sip:second@example.test",
            endpoint_id="second",
            user_agent="Second",
            candidate_id="contact:second", roster_entry=None,
            tier=3,
            order=20,
        )
        self.enterContext(patch.object(forward_candidates, "build_sip_contact_targets",
            return_value=(first, second)))
        closed: list[object] = []

        async def close_leg(leg) -> None:
            closed.append(leg)

        self.enterContext(patch.object(forward_candidates, "async_close_outbound_leg", close_leg))
        registry = self.registry
        for identity in ("first", "second"):
            self.endpoints.register(PhoneEndpoint(identity, identity, EndpointKind.SIP_ACCOUNT,
                availability=EndpointAvailability.AVAILABLE))
        registry.claim_endpoint("other-call", "first", role="source")
        registry.claims.clear()

        def prepare(**kwargs):
            return SimpleNamespace(
                candidate_id=kwargs["candidate_id"],
                endpoint_id=kwargs["endpoint_id_override"],
                tier=kwargs["tier"],
                order=kwargs["order"],
            )

        result = forward_candidates.GroupCandidates()
        await forward_candidates.async_prepare_group_candidates(
            result,
            forward_candidates.GroupCandidateRuntime(
                registry=registry,
                endpoint_registry=None,
                browser_legs_for_member=lambda *_args: (),
                logical_endpoint_for_member=lambda *_args: logical,
                prepare_outbound_leg=prepare,
            ),
            call_id="source-call",
            invite=SimpleNamespace(
                call_id="source-call",
                caller="Caller",
                source_host="caller.local",
            ),
            members=["Desk"],
            peers=[],
            roster_entries=[],
            local_name="Caller",
            ring_policy=SimpleNamespace(member_tiers={"desk": 1}),
            source_endpoint_id="source",
            group_name="Office",
        )

        self.assertEqual([leg.endpoint_id for leg in result.attempts], ["second"])
        self.assertEqual([leg.endpoint_id for leg in closed], ["first"])
        self.assertEqual(result.preflight_failures[0][2].value, "busy")
        self.assertIs(result.attempts[0].claim_receipt, result.claims["second"])
        self.assertTrue(result.claims["second"].current)


if __name__ == "__main__":
    unittest.main()
