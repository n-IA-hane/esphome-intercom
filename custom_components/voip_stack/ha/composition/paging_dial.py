# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Compose one retain-all account Dial with independently owned paging outputs."""

from __future__ import annotations

from ...drivers.ws.dial import DocumentOffers

import asyncio
from dataclasses import dataclass, field, replace
from functools import partial
from collections.abc import Callable
from typing import ClassVar

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from ...pbx.call.phases import LegKind
from ...pbx.plan.dial_plan import RingPolicy
from ...apps.paging import PagingStatus
from ...core.sip import make_call_id
from ...core.sip_contacts import ContactLease
from ...pbx.dial.dial_fork import DialDisposition, DialOutcome
from ...core.task_cleanup import async_wait_for_cleanup
from ...core.transactions import after_commit
from ..configuration.duration_policy import resolve_service_timeout
from .routing.endpoint_dialing import EndpointDialer, OutboundLegPolicy
from .routing.endpoint_routing import EndpointRouteResolver
from .routing.group_candidates import GroupOfferSource, GroupCandidateRuntime, GroupCandidates, async_prepare_account_candidates
from ...drivers.ws.dial import BrowserLeg
from ...drivers.sip.outbound_attempts import OutboundLeg, async_close_outbound_leg
from ...pbx.call.control import CallControl
from ...pbx.call.session import CallSession, CleanupStage, SessionHandoff
from ...pbx.call.termination import TerminationIntent
from ...pbx.dial.dial_attempt import DialAttempt
from ...pbx.call.application_receipt import ApplicationCommitReceipt
from ...pbx.account.phone_endpoint import PhoneEndpoint
from .routing.ring_group_fork import build_offer_candidates
from ...pbx.plan.ringing_policy import resolve_ringing_timeout
from ...pbx.plan.roster import RosterEntry
from ..runtime.entry import VoipStackRuntime, call_runtime_artifacts, require_runtime_data
from ..sip.signaling import enable_reused_tcp_connection, uri_transport
from ..media.browser_paging import PreparedPagingOutput, prepare_browser_paging_output
from ..media.local_application import LocalCallApplication
from ..media.paging_delivery import PagingDelivery
from ..media.paging_sip import SipPagingContact
from ..directory.application_targets import ApplicationCallPreparation, application_call_routes


@dataclass(slots=True)
class BrowserPagingApplication(LocalCallApplication):
    """The paging policy owns a set of independently admitted document outputs."""

    owner: ClassVar[str] = "paging"
    endpoint_id: str = ""
    two_way: bool = False
    outputs: dict[str, PreparedPagingOutput] = field(default_factory=dict)
    dial_attempt: DialAttempt | None = None

    def output_for(self, document_id):
        output = self.outputs.get(str(document_id))
        return output if output is not None and not output.retired else None

    async def answer(self):
        self.require_current()
        if not self.answered:
            raise ServiceValidationError("The paging output has not been admitted")

    async def forward(self, *_args, **_kwargs):
        raise ServiceValidationError("A paging recipient cannot be forwarded")

    async def close(self, reason):
        await asyncio.gather(*(output.close(reason) for output in tuple(self.outputs.values())))

    def adopt_output(self, output: PreparedPagingOutput) -> None:
        from ...core.transactions import preserve
        from ...pbx.call.answer import claim_runtime_answer

        participant = output.participant
        session, registry = self.session, call_runtime_artifacts(self.hass)
        with SessionHandoff(registry, session):
            preserve(self, "answered")
            preserve(output, "committed")
            def answer():
                return claim_runtime_answer(registry, session, owner=self.owner,
                    caller=session.caller, callee=session.callee, route_kind="paging",
                    endpoint_id=self.endpoint_id, dest_endpoint_id=self.endpoint_id)
            if not session.answer_committed and not session.claim_answer(session.token, answer):
                raise RuntimeError("The paging answer lost admission")
            if not registry.observe_leg(session.call_id, participant, kind=LegKind.BROWSER, role='browser_phone',
                    endpoint_id=self.endpoint_id, state="in_call", generation=session.generation):
                raise RuntimeError("The paging participation changed")
            self.answered = True
            output.committed = True

def stage_browser_paging(application):
    """Publish the application once; each Dial offer owns its own descriptor."""
    application.require_current()
    session, registry = application.session, call_runtime_artifacts(application.hass)
    session.update_metadata(application="browser_paging")
    registry.own_resource(session.call_id, f"browser_paging:{session.call_id}", application,
        lambda _reason: None, generation=session.generation)


@dataclass(slots=True)
class PagingAccountDial:
    hass: HomeAssistant
    announcement_id: str
    endpoint: PhoneEndpoint
    preparation: ApplicationCallPreparation
    delivery: PagingDelivery
    status: PagingStatus
    answer_timeout: float | None
    display_name: str
    physical_phones: tuple[str, ...] = ()
    speaker_id: str = ""
    selected_leases: dict[str, tuple[str, ContactLease]] = field(default_factory=dict, init=False)
    candidates: GroupCandidates = field(default_factory=GroupCandidates, init=False)
    contacts: dict[str, SipPagingContact] = field(default_factory=dict, init=False)
    session: CallSession = field(init=False)
    initial_control: CallControl = field(init=False)
    receipt: ApplicationCommitReceipt | None = field(default=None, init=False)

    def __post_init__(self):
        # Capture the initial control before any application attachment can fail.
        self.session = call_runtime_artifacts(self.hass).upsert(make_call_id("ha"),
            state="ringing", owner="paging", caller=self.display_name, callee=self.endpoint.name,
            route_kind="paging", endpoint_id=self.endpoint.endpoint_id, dest_endpoint_id=self.endpoint.endpoint_id,
            session_device_id=self.endpoint.device_id, application_ringing_owned=True,
            announcement_id=self.announcement_id, application="paging", paging_speaker_id=self.speaker_id,
            answer_mode="manual" if self.delivery.two_way else "auto",
            audio_direction="sendrecv" if self.delivery.two_way else "recvonly")
        self.initial_control = self.session.control

    def attach_application(self) -> BrowserPagingApplication:
        session = self.session
        application = BrowserPagingApplication(self.hass, session, None,
            RosterEntry(f"paging:{self.announcement_id}", name=self.display_name), self.preparation.local_ip,
            endpoint_id=self.endpoint.endpoint_id, outgoing=True, two_way=self.delivery.two_way,
            resource_key=f"automation:{session.call_id}")
        session.add_resource(application.resource_key, application, application.close, stage=CleanupStage.MEDIA)
        session.control.bind_application(application)
        self.receipt = ApplicationCommitReceipt.capture(session, application)
        application.commit_receipt = self.receipt
        return application

    async def prepare_contacts(self, runtime: VoipStackRuntime, policy: RingPolicy) -> None:
        registry = call_runtime_artifacts(self.hass)
        local_ip = self.preparation.local_ip
        resolver = EndpointRouteResolver(self.hass, local_ip, int(runtime.transport_config["sip_port"]))
        dialer = EndpointDialer(self.hass, local_ip, runtime.transport_config, resolver,
            uri_transport, enable_reused_tcp_connection, advertised_ip=runtime.services.get("sip_remote_address"))
        first = True
        selected = {}
        if self.physical_phones:
            manager = runtime.physical_phones
            if self.delivery.two_way or manager is None:
                raise ServiceValidationError("Physical paging requires managed one-way receivers")
            for identity in self.physical_phones:
                lease = manager.paging_lease(identity, self.endpoint.endpoint_id)
                if lease is not None:
                    selected[lease.uri] = (identity, lease)
            if not selected:
                raise ServiceValidationError("No verified registration for the selected physical phones")

        def prepare(**kwargs):
            nonlocal first
            if self.physical_phones:
                match = selected.get(kwargs["uri_override"])
                entry = kwargs["roster_entry_override"]
                if not match or entry is None or match[1] not in entry.contact_leases:
                    return None
            outbound = dialer.prepare_outbound_leg(**kwargs, policy=OutboundLegPolicy(
                call_id=self.session.call_id if first else "", local_uri_user="Announcement", allow_video=False))
            if outbound is not None:
                first = False
                if self.physical_phones:
                    self.selected_leases[outbound.candidate_id] = match
            return outbound

        peers, entries = application_call_routes(self.hass, self.preparation)
        await async_prepare_account_candidates(self.candidates, GroupCandidateRuntime(
            registry=registry, endpoint_registry=runtime.endpoints,
            browser_legs_for_member=lambda member, _peers, _entries: () if self.physical_phones else dialer.browser_legs_for_endpoint(
                self.endpoint, member, include_popup_wakeup=False),
            logical_endpoint_for_member=lambda _member, _peers, _entries: self.endpoint,
            prepare_outbound_leg=prepare), call_id=self.session.call_id,
            members=[self.endpoint.username or self.endpoint.endpoint_id], peers=peers,
            roster_entries=entries, local_name=self.display_name, ring_policy=policy,
            group_name=self.endpoint.name, source=GroupOfferSource(rtp_port_index=0))

    def current_receiver(self, attempt: OutboundLeg) -> bool:
        """Fence delayed offers and answers against reassignment or lease turnover."""
        if not self.physical_phones:
            return True
        manager = require_runtime_data(self.hass).physical_phones
        saved = self.selected_leases.get(attempt.candidate_id)
        return bool(manager and saved and str(attempt.uri) == saved[1].uri
                    and manager.paging_lease(saved[0], self.endpoint.endpoint_id) == saved[1])

    async def dial_sip(self, attempt: OutboundLeg, timeout: float):
        if not self.current_receiver(attempt):
            return DialOutcome(DialDisposition.UNAVAILABLE, reason="physical_phone_changed")
        return await self.contacts[attempt.candidate_id].dial(
            self.endpoint.name, timeout, two_way=self.delivery.two_way)

    def stage_sip(self) -> None:
        registry = call_runtime_artifacts(self.hass)
        for attempt in self.candidates.attempts:
            contact = SipPagingContact(self.hass, registry, self.receipt, attempt)
            contact.stage()
            self.contacts[attempt.candidate_id] = contact
            self.status.offer(self.endpoint.endpoint_id, attempt.candidate_id, "sip")

    def offer_document(self, dial: DialAttempt, leg: BrowserLeg, timeout: float):
        registry = call_runtime_artifacts(self.hass)
        self.status.offer(self.endpoint.endpoint_id, leg.candidate_id, "ha")
        registry.observe_leg(self.session.call_id, leg.candidate_id, kind=LegKind.BROWSER, role='browser_phone',
            endpoint_id=self.endpoint.endpoint_id, state="ringing", generation=self.session.generation,
            selection=leg.selection)
        self.session.legs[leg.candidate_id].media_client_id = leg.media_client_id
        candidate = dial.offers.candidate(leg, timeout=timeout)
        return replace(candidate, adopt=partial(self.commit_output, dial, leg,
            partial(dial.offers.prepared_for, leg)))

    async def commit_output(self, dial: DialAttempt, payload: BrowserLeg | OutboundLeg,
                            prepared_for: Callable[[], PreparedPagingOutput | SipPagingContact]) -> bool:
        """Adopt the exact prepared sink selected when this contact was offered."""
        session, registry = self.session, call_runtime_artifacts(self.hass)
        if not session.live or not self.delivery.accepting:
            return False
        if self.physical_phones and (not isinstance(payload, OutboundLeg) or not self.current_receiver(payload)):
            return False
        dial.operation.require_current()
        with SessionHandoff(registry, session):
            self.delivery.ensure_source()
            prepared = prepared_for()
            prepared.commit()
            media, close, participant = prepared.media, prepared.close, prepared.participant
            if media is None or participant is None or participant.driver is None:
                raise RuntimeError("The paging participant lost its media")
            if not self.delivery.accept(self.endpoint.endpoint_id, payload.candidate_id, media, close):
                raise RuntimeError("The paging job no longer accepts this output")
            registry.transition(session.call_id, state="in_call", expected_generation=session.generation)
            receipt = dial.adopt(payload, participant)

            def observe_output():
                if receipt.current:
                    participant.driver.observe_termination(lambda _intent: media.stop())
                    participant.driver.ensure_watcher()

            after_commit(observe_output)
        return True

    async def run(self) -> None:
        runtime = require_runtime_data(self.hass)
        registry = call_runtime_artifacts(self.hass)
        application = self.attach_application()
        policy = RingPolicy(step_timeout=resolve_service_timeout(self.hass, "contact_step_timeout"))
        await self.prepare_contacts(runtime, policy)
        budget = resolve_ringing_timeout(runtime.transport_config, account=self.endpoint, override=self.answer_timeout)
        timeout = min(budget if budget is not None else float("inf"), max(.001, self.delivery.deadline - registry.clock.time()))
        self.stage_sip()
        dial = DialAttempt(self.session, acceptance_limit=None, claims=tuple(self.candidates.claims.values()),
            offers=DocumentOffers(current=lambda leg: runtime.browser_documents.is_current(leg.presence_record), prepare=lambda leg, choice: prepare_browser_paging_output(application, leg, choice)),
            )
        application.dial_attempt = dial
        try:
            if self.candidates.browser_legs:
                stage_browser_paging(application)
            offers, payloads = build_offer_candidates(attempts=self.candidates.attempts,
                browser_legs=self.candidates.browser_legs, preflight_failures=self.candidates.preflight_failures,
                dial_sip=partial(self.dial_sip, timeout=timeout),
                close_sip=lambda attempt, _mode: self.contacts[attempt.candidate_id].close(),
                adopt_sip=lambda attempt: self.commit_output(dial, attempt,
                    partial(self.contacts.__getitem__, attempt.candidate_id)),
                browser_candidate=lambda leg: self.offer_document(dial, leg, timeout))
            for candidate in offers:
                self.status.offer(self.endpoint.endpoint_id, candidate.candidate_id, "account")
            result = await dial.run_candidates(offers, payloads,
                strategy=policy.strategy, tier_strategies=policy.tier_strategies, step_timeout=policy.step_timeout,
                overall_timeout=max(.001, self.delivery.deadline - registry.clock.time()))
        finally:
            dial.operation.finish()
            await dial.close_offers()
        for candidate, outcome in result.outcomes:
            if not outcome.answered:
                self.status.skip(self.endpoint.endpoint_id, candidate.candidate_id, outcome.reason or outcome.disposition.value)

    async def close(self, intent: TerminationIntent) -> None:
        if self.receipt is not None:
            task = self.receipt.terminate_if_current(intent)
        elif self.session.live and self.session.control is self.initial_control:
            task = self.session.start_termination(intent)
        else:
            task = None
        if task is not None:
            await async_wait_for_cleanup(task)

    async def release_unadopted(self) -> None:
        await asyncio.gather(*(async_close_outbound_leg(attempt, bye_or_cancel=True)
            for attempt in self.candidates.attempts))
