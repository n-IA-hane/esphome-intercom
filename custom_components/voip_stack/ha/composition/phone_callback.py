"""Originate through a registered phone, then hand the answered leg to routing."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING

from homeassistant.core import ServiceCall
from homeassistant.exceptions import ServiceValidationError

from ...core.sip import make_call_id
from ...drivers.sip.audio_acquisition import bind_invite_audio
from ...drivers.sip.calls import attach_sip_client
from ...drivers.sip.contact_targets import SipContactTarget, build_sip_contact_targets
from ...drivers.sip.dialog_observations import confirmed_outgoing_dialog
from ...drivers.sip.outbound_attempts import OutboundLeg, async_close_outbound_leg
from ...drivers.sip.outbound_dial import async_dial_outbound_leg
from ...drivers.sip.sip_participation_driver import SipLegDriver
from ...pbx.call.causes import TerminalReason
from ...pbx.call.operations import CallOperation
from ...pbx.call.origin import CallOrigin, CallPermissions
from ...pbx.call.route_selection import DestinationSelection
from ...pbx.call.session import CallLeg, CleanupStage
from ...pbx.call.termination import TerminationIntent
from ...pbx.dial.dial_fork import DialCandidate, DialDisposition, DialForkController, DialOutcome
from ...pbx.dial.forward_plan import ForwardAdmission, ForwardRequest
from ...pbx.dial.offers import LegCloseMode
from ...pbx.dial.preflight import endpoint_preflight_disposition
from ...pbx.plan.dial_plan import RingPolicy
from ...pbx.plan.errors import PlanAdmissionError
from ...pbx.plan.ringing_policy import resolve_ringing_timeout
from ..configuration.duration_policy import resolve_service_timeout
from ..directory.application_targets import application_call_routes, async_prepare_application_calls
from ..runtime.entry import require_runtime_data
from ..runtime.phone_commands import OriginateRequest, PhoneActionResult, PhoneHandle, PhoneOperation
from ..services.softphone_commands import bind_service_call_controller
from .routing.endpoint_dialing import EndpointDialer, OutboundLegPolicy

if TYPE_CHECKING:
    from ...pbx.call.media_capabilities import SourceMediaCapabilities
    from ...pbx.plan.peer import Peer
    from ...pbx.plan.roster import RosterEntry
    from ..runtime.entry import VoipStackRuntime


@dataclass(slots=True)
class CallbackContact:
    """Keep the original A leg and its reservation until Dial disposes of it."""

    operation: CallOperation
    dialer: EndpointDialer
    target: SipContactTarget
    destination: str
    displayed_number: str
    source_user: str
    peers: list[Peer]
    entries: list[RosterEntry]
    timeout: float | None
    capabilities: SourceMediaCapabilities
    attempt: OutboundLeg | None = None
    participant: CallLeg | None = None

    async def dial(self) -> DialOutcome:
        self.operation.require_current()
        session = self.operation.session
        registry = session.state_runtime
        target = self.target
        attempt = self.dialer.prepare_outbound_leg(
            member=target.member, peers=self.peers, roster_entries=self.entries,
            local_name=self.destination, uri_override=target.uri,
            endpoint_id_override=target.endpoint_id, roster_entry_override=target.roster_entry,
            source_call_id=session.call_id, local_rtp_port_index=0,
            source_capabilities=self.capabilities,
            policy=OutboundLegPolicy(local_uri_user=self.displayed_number),
        )
        if attempt is None:
            return DialOutcome(DialDisposition.UNAVAILABLE)
        self.attempt = attempt
        client = attempt.client
        wire_id = client.dialog_ids.call_id
        attach_sip_client(
            registry, session.call_id, wire_id, client,
            endpoint_id=target.endpoint_id, role="caller", state="calling",
        )
        self.participant = session.legs[wire_id]
        session.add_resource(
            f"callback_ports:{wire_id}", attempt.ports,
            lambda _reason: attempt.ports.release(), stage=CleanupStage.RESERVATION,
        )
        driver = self.participant.driver
        if not isinstance(driver, SipLegDriver):
            raise RuntimeError("The callback lost its SIP driver")
        driver.bind_originating_account(self.source_user)
        bind_invite_audio(client, attempt.ports)
        return await async_dial_outbound_leg(
            attempt, display_name=target.member, ringing_timeout=self.timeout,
        )

    def prepare_close(self, mode: LegCloseMode) -> None:
        if self.attempt is not None and mode is LegCloseMode.ANSWERED_ELSEWHERE:
            self.attempt.client.cancel_reason = "answered_elsewhere"

    async def close(self, mode: LegCloseMode) -> None:
        self.prepare_close(mode)
        if self.attempt is None:
            return
        session = self.operation.session
        if self.participant is None:
            await async_close_outbound_leg(self.attempt, bye_or_cancel=True)
        elif await session.state_runtime.close_leg(session.call_id, self.participant, reason="callback_lost"):
            if not session.live:
                # Termination owns the captured reservation after preemption.
                return
            lease = session.release_resource(
                f"callback_ports:{self.participant.leg_id}", value=self.attempt.ports
            )
            if lease is not None:
                self.attempt.ports.release()

    def accept(self) -> bool:
        if not self.operation.current or self.attempt is None or self.participant is None:
            return False
        session = self.operation.session
        registry = session.state_runtime
        if confirmed_outgoing_dialog(
            registry, session, self.attempt.client, participant=self.participant
        ) is None:
            return False
        if not registry.observe_leg(
            session.call_id, self.participant, role="caller", state="in_call", generation=session.generation
        ):
            return False
        driver = self.participant.driver
        if not isinstance(driver, SipLegDriver):
            raise RuntimeError("The callback lost its SIP driver")
        driver.ensure_watcher()
        return True


@dataclass(frozen=True, slots=True)
class SipPhoneCallback:
    runtime: VoipStackRuntime
    dialer: EndpointDialer
    forwarding: ForwardAdmission

    async def originate(
        self, call: ServiceCall, phone: PhoneHandle, request: OriginateRequest
    ) -> PhoneActionResult:
        from ...drivers.sip.callback_offer import callback_capabilities

        preparation = await async_prepare_application_calls(call.hass)
        if require_runtime_data(call.hass) is not self.runtime or self.runtime.forwarding is not self.forwarding:
            raise ServiceValidationError("Phone routing changed before the callback")
        endpoint = self.runtime.endpoints.require(phone.endpoint_id)
        reason = endpoint_preflight_disposition(endpoint, call_id="")
        if reason is not None:
            raise ServiceValidationError(f"The calling phone is {reason.value}")
        peers, entries = application_call_routes(call.hass, preparation)
        contacts = tuple(
            target for target in build_sip_contact_targets(
                (endpoint.endpoint_id,), entries, policy=RingPolicy()
            )
            if (target.contact.media.registered and target.contact.lease is not None
                and target.contact.lease.account_username.casefold() == endpoint.username.casefold())
        )
        if not contacts:
            raise ServiceValidationError("The calling phone has no registered SIP contact")
        destination = request.destination.strip()
        if destination.casefold() in {alias.casefold() for alias in endpoint.route_aliases()}:
            raise ServiceValidationError("The calling phone cannot call itself")
        from ...pbx.plan.pbx_routing import roster_entry_for_target

        presentation = roster_entry_for_target(destination, entries)
        displayed_number = presentation.extension if presentation is not None else ""
        if not displayed_number:
            digits = destination.removeprefix("+")
            displayed_number = destination if digits.isascii() and digits.isdigit() else "pbx"
        timeout = resolve_ringing_timeout(self.runtime.transport_config, account=endpoint)
        step_timeout = resolve_service_timeout(call.hass, "contact_step_timeout")
        capabilities = callback_capabilities(
            send=request.send_video, receive=call.data.get("receive_video", True)
        )
        registry = self.forwarding.registry
        session = registry.upsert(
            make_call_id("ha"), state="calling", owner="router", caller=endpoint.name,
            callee=destination, source_endpoint_id=phone.endpoint_id, endpoint_id=phone.endpoint_id,
            session_device_id=phone.device_id, caller_number=endpoint.extension or endpoint.username,
            called_number=destination, called_number_raw=destination,
            dialed_target=destination, direction="outgoing",
            outbound_trunk_id=call.data.get("trunk_id", ""),
        )
        try:
            session.set_routing(
                origin=CallOrigin(ingress="extension", origin="ha", codec_account_id=endpoint.endpoint_id),
                permissions=CallPermissions((endpoint.endpoint_id,)),
            )
            bind_service_call_controller(registry, session.call_id, call, endpoint_id=phone.endpoint_id)
            registry.claim_endpoint(session.call_id, endpoint.endpoint_id, role="source")
            operation = session.executor.admit("phone-callback", scope="callback")
            branches = {
                target.candidate_id: CallbackContact(
                    operation, self.dialer, target, destination, displayed_number, endpoint.sip_uri_user,
                    peers, entries, timeout, capabilities,
                )
                for target in contacts
            }
            fork = DialForkController(session, (
                DialCandidate(key, branch.dial, branch.close, tier=branch.target.tier,
                              order=branch.target.order, endpoint_id=endpoint.endpoint_id,
                              before_close=branch.prepare_close)
                for key, branch in branches.items()
            ), overall_timeout=timeout if timeout is not None else float("inf"), step_timeout=step_timeout)
            operation.spawn(self._connect(
                operation, fork, branches, DestinationSelection(destination), call.data.get("trunk_id", "")
            ), name="await-origin")
        except BaseException:
            registry.request_termination(session.call_id, TerminationIntent(TerminalReason.CANCELLED),
                                         generation=session.generation)
            raise
        return PhoneActionResult(
            operation=PhoneOperation.ORIGINATE, phone=phone, destination=destination,
            call_id=session.call_id, state="calling",
        )

    async def _connect(
        self, operation: CallOperation, fork: DialForkController, branches: dict[str, CallbackContact],
        destination: DestinationSelection, trunk_id: str,
    ) -> None:
        session = operation.session
        try:
            result = await fork.run(lambda winner, _: branches[winner.candidate_id].accept())
            operation.require_current()
            if result.winner is None:
                operation.terminate(TerminationIntent(result.outcome.terminal_reason or TerminalReason.NO_ANSWER))
                return
            source = branches[result.winner.candidate_id].participant
            if source is None or source.driver is None:
                raise RuntimeError("The answered callback leg has ended")
            source.driver.require_current()
            await self.forwarding.admit(ForwardRequest(
                call_id=session.call_id, selection=destination, on_failure="terminate",
                expected_state="", expected_sequence=0, initial_selection=True,
                trunk_id=trunk_id, precondition=None, control_endpoint_id="",
                resolved_decision=None, ring_timeout=None, queue_offer=None, source_driver=source.driver,
                source_authority=operation,
            ))
        except PlanAdmissionError as error:
            if operation.current:
                operation.terminate(TerminationIntent(error.cause))
        except BaseException as error:
            if operation.current:
                cause = TerminalReason.CANCELLED if isinstance(error, asyncio.CancelledError) else TerminalReason.ROUTE_FAILED
                operation.terminate(TerminationIntent(cause))
            raise
        finally:
            operation.finish()
