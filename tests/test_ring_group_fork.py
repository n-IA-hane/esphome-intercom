"""Behavioral tests for ring-group fork adapters."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import importlib
import importlib.util
from pathlib import Path
import sys
import types
import unittest
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components" / "voip_stack"
MODULE = ROOT / "custom_components" / "voip_stack" / "ha/composition/routing/ring_group_fork.py"
PACKAGE = "voip_stack_ring_group_fork_test"


def _load_module():
    package = types.ModuleType(PACKAGE)
    package.__path__ = [str(COMPONENT)]
    sys.modules[PACKAGE] = package

    # Use the actual pure fork types and reducer; only transport adapters below
    # remain controlled boundaries for this software test.
    _retained_dial_fork = importlib.import_module(f"{PACKAGE}.pbx.dial.dial_fork")

    close_calls: list[tuple[object, bool]] = []

    async def close_outbound_leg(leg, *, bye_or_cancel=False):
        close_calls.append((leg, bye_or_cancel))

    # Load the real leg records; only their transport boundaries and cleanup
    # collector are controlled here. New leg lifecycle fields keep their real
    # construction semantics instead of being invented by this fixture.
    for name, exported in (("drivers.sip.sip_client", "SipCallClient"),
                           ("drivers.sip.sip_video_relay", "SipVideoRtpRelay")):
        boundary = types.ModuleType(f"{PACKAGE}.{name}")
        setattr(boundary, exported, object)
        sys.modules[boundary.__name__] = boundary
    spec = importlib.util.spec_from_file_location(f"{PACKAGE}.drivers.sip.outbound_attempts", (COMPONENT / "drivers/sip/outbound_attempts.py"))
    assert spec is not None and spec.loader is not None
    outbound = importlib.util.module_from_spec(spec)
    sys.modules[outbound.__name__] = outbound
    spec.loader.exec_module(outbound)
    outbound.async_close_outbound_leg = close_outbound_leg

    candidates = types.ModuleType(f"{PACKAGE}.ha.composition.routing.group_candidates")
    candidates.PreflightFailure = tuple
    sys.modules[candidates.__name__] = candidates

    module_name = f"{PACKAGE}.ha.composition.routing.ring_group_fork"
    spec = importlib.util.spec_from_file_location(module_name, MODULE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module, close_calls


ring_group_fork, CLOSE_CALLS = _load_module()
_Disposition = ring_group_fork.DialDisposition
_Outcome = ring_group_fork.DialOutcome
_CloseMode = ring_group_fork.LegCloseMode
_Candidate = sys.modules[f"{PACKAGE}.pbx.dial.dial_fork"].DialCandidate
_OutboundLeg = sys.modules[f"{PACKAGE}.drivers.sip.outbound_attempts"].OutboundLeg
_BrowserLeg = importlib.import_module(f"{PACKAGE}.drivers.ws.dial").BrowserLeg
_Registry = importlib.import_module(f"{PACKAGE}.pbx.runtime.registry").CallRegistry
_Documents = importlib.import_module(f"{PACKAGE}.pbx.account.browser_documents").BrowserDocuments
_RouteChoice = importlib.import_module(f"{PACKAGE}.pbx.call.route_selection").RouteChoice
_parse_uri = importlib.import_module(f"{PACKAGE}.core.sip").parse_sip_uri


@dataclass
class PreparedPort:
    """Controlled media boundary; the Dial and contact leases remain real."""

    committed: bool = False
    retired: bool = False

    async def rollback(self):
        self.retired = True


class RingGroupForkTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.registry = _Registry(allow_dark_sessions=True)
        self.session = self.registry.upsert("conversation", state="ringing", owner="router")
        self.documents = _Documents()
        self.owners = []
        self.prepared = []

    async def asyncTearDown(self):
        for owner in reversed(self.owners):
            await owner.close()
        self.documents.close()
        self.assertTrue(all(port.retired for _leg, _choice, port in self.prepared))

    async def _prepare_browser(self, leg, choice):
        port = PreparedPort()
        self.prepared.append((leg, choice, port))
        return port

    def _document(self, endpoint_id="kitchen", document_id="tab-one"):
        contact = self.documents.acquire(endpoint_id, document_id, object(), "owner")
        return _BrowserLeg(endpoint_id, endpoint_id, endpoint_id.title(), "device",
            media_client_id=document_id, presence_token=contact.token, presence_record=contact)

    def _fork(self, **kwargs):
        result = ring_group_fork.build_ring_group_fork(session=self.session,
            document_current=lambda leg: self.documents.is_current(leg.presence_record),
            prepare_browser=self._prepare_browser, **kwargs)
        self.owners.append(result[2])
        return result

    def test_account_offer_keeps_pending_and_timeout_semantics(self):
        for results, pending, expected in [
            ([], True, "timeout"), (["busy"], True, "timeout"),
            (["busy", "timeout"], False, "timeout"), (["dnd", "timeout"], False, "timeout"),
            (["busy", "dnd"], False, "busy"), (["declined"], False, "declined"),
            (["media_incompatible"], False, "media_incompatible"),
            ([], False, "transport_unreachable"),
        ]:
            with self.subTest(results=results, pending=pending):
                outcomes = [_Outcome(_Disposition(value)) for value in results]
                self.assertEqual(ring_group_fork.account_offer_outcome(outcomes, pending=pending), expected)

    async def test_child_timeout_or_cancellation_preserves_the_call_owned_decision(self) -> None:
        for timeout in (.01, None):
            with self.subTest(timeout=timeout):
                future = asyncio.get_running_loop().create_future()
                browser_leg = self._document(document_id=f"tab-{timeout}")
                fork, _payloads, owner = self._fork(
                    sip_port=5060, route_future=future, attempts=[],
                    browser_legs=[browser_leg], preflight_failures=[],
                )
                task = asyncio.create_task(fork[0].dial())
                if timeout is None:
                    await asyncio.sleep(0)
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                else:
                    # The common fork owns deadlines. Expiry cancels only its
                    # child waiter, never the call or document's response box.
                    with self.assertRaises(TimeoutError):
                        await asyncio.wait_for(task, timeout)
                self.assertFalse(future.done())
                self.assertFalse(owner.offers.pending[browser_leg.candidate_id].response.done())
                self.assertTrue(owner.accepting)
                self.assertTrue(owner.offers.respond(_RouteChoice(action="answer_ha",
                    endpoint_id="kitchen", media_client_id=browser_leg.media_client_id)))
                self.assertIs((await fork[0].dial()).disposition, _Disposition.ANSWERED)
                self.assertFalse(future.done())
                await owner.close()

    async def test_browser_answer_selects_the_requested_endpoint(self) -> None:
        future = asyncio.get_running_loop().create_future()
        browser_leg = self._document()
        sibling = self._document(document_id="tab-two")
        fork, payloads, owner = self._fork(
            sip_port=5060,
            route_future=future,
            attempts=[],
            browser_legs=[browser_leg, sibling],
            preflight_failures=[],
        )

        choice = _RouteChoice(action="answer_ha", endpoint_id="kitchen", media_client_id="tab-one")
        self.assertTrue(owner.offers.respond(choice))
        outcome = await fork[0].dial()

        self.assertEqual(fork[0].candidate_id, "browser:kitchen:tab-one")
        self.assertIs(outcome.disposition, _Disposition.ANSWERED)
        self.assertIs(payloads[browser_leg.candidate_id], browser_leg)
        self.assertIs(owner, self.session.artifacts.dial_attempt)
        self.assertEqual(owner.offers.choice_for(browser_leg), choice)
        self.assertIs(self.prepared[0][0], browser_leg)
        self.assertFalse(owner.offers.pending[sibling.candidate_id].response.done())
        self.assertFalse(future.done())

    async def test_source_cancel_remains_a_control_outcome(self) -> None:
        future = asyncio.get_running_loop().create_future()
        fork, _payloads, _owner = self._fork(
            sip_port=5060,
            route_future=future,
            attempts=[],
            browser_legs=[],
            preflight_failures=[
                ("busy", "ws3", _Disposition.BUSY, 0, 0)
            ],
        )

        busy = await fork[0].dial()
        future.set_result({"action": "cancel"})
        cancelled = await fork[1].dial()

        self.assertIs(busy.disposition, _Disposition.BUSY)
        self.assertEqual(fork[1].candidate_id, "caller:route-control")
        self.assertIs(
            cancelled.disposition,
            _Disposition.SOURCE_CANCELLED,
        )

    async def test_initial_invite_preserves_default_and_respects_shorter_limits(self):
        timer_b = importlib.import_module(f"{PACKAGE}.core.sip_transaction").SIP_TIMER_B

        class Client:
            dialog = None
            last_sip_status_code = 0

            async def invite(self, **kwargs):
                self.budget = kwargs["timeout"]
                return "timeout"

        for member, limit, configured, expected in (
            ("desk", None, None, 8), ("mobile", 45, None, 8), ("mobile", 5, None, 5),
            ("mobile", None, 1, 1), ("mobile", 45, 60, timer_b), ("desk", 5, 32, 5),
        ):
            with self.subTest(member=member, limit=limit, configured=configured):
                client = Client()
                leg = _OutboundLeg(member=member, client=client, ports=None,
                    uri=_parse_uri(f"sip:{member}@phone.local"), endpoint_id=member,
                    candidate_id=f"sip:{member}")
                fork, _, _ = self._fork(sip_port=5070, ring_timeout=limit, invite_timeout=configured,
                    route_future=asyncio.get_running_loop().create_future(),
                    attempts=[leg], browser_legs=[], preflight_failures=[])
                try:
                    await fork[0].dial()
                    self.assertEqual(client.budget, expected)
                finally:
                    await fork[0].close(_CloseMode.CLOSE)
                    CLOSE_CALLS.clear()

    async def test_sip_answer_and_loser_cleanup_preserve_signaling(self) -> None:
        CLOSE_CALLS.clear()
        future = asyncio.get_running_loop().create_future()

        class Client:
            dialog = None
            dialog_ids = SimpleNamespace(call_id="branch-1")
            last_sip_status_code = 200

            async def invite(self, **kwargs):
                self.invite_kwargs = kwargs
                return "ringing"

            async def wait_for_final(self, timeout=None):
                self.final_timeout = timeout
                self.dialog = object()
                return "in_call"

        client = Client()
        leg = _OutboundLeg(
            candidate_id="sip:ws3",
            client=client,
            uri=_parse_uri("sip:427@phone.local"),
            member="WS3",
            tier=1,
            order=2,
            endpoint_id="ws3",
            ports=None,
        )
        fork, payloads, _owner = self._fork(
            sip_port=5070,
            route_future=future,
            attempts=[leg],
            browser_legs=[],
            preflight_failures=[],
        )

        outcome = await fork[0].dial()
        await fork[0].close(_CloseMode.CANCEL_OR_BYE)

        self.assertIs(outcome.disposition, _Disposition.ANSWERED)
        self.assertEqual(client.invite_kwargs["remote_sip_port"], 5060)
        self.assertEqual(client.invite_kwargs["request_uri"], "sip:427@phone.local")
        self.assertIsNone(client.final_timeout)
        self.assertIs(payloads["sip:ws3"], leg)
        self.assertEqual(CLOSE_CALLS, [(leg, True)])

    async def test_parallel_sip_ringing_is_published_once(self) -> None:
        future = asyncio.get_running_loop().create_future()
        published: list[str] = []

        class Client:
            dialog = None
            last_sip_status_code = 486

            def __init__(self, call_id: str) -> None:
                self.dialog_ids = SimpleNamespace(call_id=call_id)

            async def invite(self, **_kwargs):
                return "ringing"

            async def wait_for_final(self, timeout=None):
                self.final_timeout = timeout
                return "busy"

        def leg(call_id: str):
            return _OutboundLeg(
                candidate_id=f"sip:{call_id}",
                client=Client(call_id),
                uri=_parse_uri(f"sip:{call_id}@phone.local:5060"),
                member=call_id,
                tier=0,
                order=0,
                endpoint_id=call_id,
                ports=None,
            )

        fork, _payloads, _owner = self._fork(
            sip_port=5060,
            route_future=future,
            attempts=[leg("one"), leg("two")],
            browser_legs=[],
            preflight_failures=[],
            on_ringing=lambda: published.append("ringing"),
        )

        first, second = await asyncio.gather(fork[0].dial(), fork[1].dial())

        self.assertIs(first.disposition, _Disposition.BUSY)
        self.assertIs(second.disposition, _Disposition.BUSY)
        self.assertEqual(published, ["ringing"])

    async def test_remote_failure_status_survives_the_sip_candidate_adapter(self) -> None:
        class Client:
            dialog = None
            dialog_ids = SimpleNamespace(call_id="unavailable-branch")
            last_sip_status_code = 503

            async def invite(self, **_kwargs):
                return "sip_503"

        leg = _OutboundLeg(candidate_id="unavailable-branch", client=Client(), ports=None,
            uri=_parse_uri("sip:desk@phone.local:5060"),
            member="Desk", tier=0, order=0, endpoint_id="desk")
        fork, _payloads, _owner = self._fork(
            sip_port=5060, route_future=asyncio.get_running_loop().create_future(),
            attempts=[leg], browser_legs=[], preflight_failures=[])
        outcome = await fork[0].dial()
        self.assertIs(outcome.disposition, _Disposition.UNAVAILABLE)
        self.assertEqual(outcome.status, 503)
        self.assertEqual(outcome.reason, "sip_503")

    async def test_retired_branch_cannot_be_revived_by_late_signaling(self):
        phases = importlib.import_module(f"{PACKAGE}.pbx.call.phases")
        client = SimpleNamespace(dialog_ids=SimpleNamespace(call_id="retired-offer"))
        outbound = _OutboundLeg(candidate_id="retired-offer", client=client, ports=None,
            uri=_parse_uri("sip:desk@phone.local:5060"),
            member="Desk", tier=0, order=0, endpoint_id="desk")
        observers = importlib.import_module(f"{PACKAGE}.drivers.sip.dial_participant")
        observe = observers.group_leg_observer(self.registry, self.session)
        observe(outbound, "calling")
        participant = self.session.legs["retired-offer"]
        with self.session.mutation_transaction():
            self.registry.retire_leg(self.session.call_id, participant,
                endpoint_id="desk", generation=self.session.generation)
        observe(outbound, "in_call")
        self.assertIs(self.session.legs[participant.leg_id], participant)
        self.assertIs(participant.phase, phases.LegPhase.CLOSING)
        self.assertEqual(participant.state, "calling")
        close = observers.group_leg_closer(self.registry, self.session)
        await close(outbound, _CloseMode.CANCEL_OR_BYE)
        self.assertTrue(participant.closed)
        self.assertNotIn(participant.leg_id, self.session.legs)
        observe(outbound, "remote_ringing")
        observe(outbound, "in_call")
        self.assertNotIn(participant.leg_id, self.session.legs)
