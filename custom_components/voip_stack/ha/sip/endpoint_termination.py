# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Remote SIP endpoint termination with one teardown owner."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging

from homeassistant.core import HomeAssistant

from ..runtime.tasks import create_runtime_task
from ..runtime.entry import call_runtime_artifacts as call_registry
from ...pbx.call.phases import LegKind, LegPhase, SessionPhase
from ...pbx.call.termination import TerminationInitiator, TerminationIntent, TerminationPreparation
from ...drivers.sip.termination import SipTerminalEvent, SipTerminationPreparation, parse_sip_terminal
from .signaling import prepare_sip_termination
from ..runtime.entry import call_runtime_artifacts, integration_services
from ...pbx.call.causes import TerminalReason
_LOGGER = logging.getLogger(__name__)

__all__ = ["EndpointTerminationHandler"]


def _departed_caller(registry, session, leg, prepared):
    """Capture only the incoming SIP account whose confirmed dialog ended."""
    if (leg is None or leg.kind is not LegKind.SIP or leg.dialog is not None
            or leg.phase not in {LegPhase.ANSWERED, LegPhase.HELD}
            or session.phase not in {SessionPhase.ESTABLISHED, SessionPhase.HELD}
            or not session.answer_committed or session.control.application is not None
            or not isinstance(prepared, SipTerminationPreparation)
            or prepared.incoming or prepared.outgoing is None):
        return None
    source = session.participants.source_endpoint_id
    if (not source or leg.endpoint_id != source or not leg.sip_call_id
            or any(other is not leg and other.endpoint_id == source for other in prepared.legs)
            or not any(item.remote and item.event is SipTerminalEvent.BYE
                       and item.call_id == leg.sip_call_id for item in prepared.received)):
        return None
    claim = registry.endpoint_claim_receipt(session.call_id, source)
    if claim is None or claim.role != "source" or claim.session is not session:
        return None
    return leg, claim


def _redial_pair(session, prepared):
    """Match only a browser-to-SIP pair with a silent alternate contact."""
    from ...drivers.sip.outbound_attempts import OutboundLeg
    from ...pbx.call.claims import EndpointClaimPhase, EndpointClaimReceipt

    if not session.answer_committed or prepared.outgoing is None or prepared.bye_sent is not None:
        return ()
    dial = session.artifacts.dial_attempt
    selected = getattr(dial, "selected_payload", None)
    if not isinstance(selected, OutboundLeg) or dial.acceptance_limit != 1:
        return ()
    leg, client = prepared.outgoing
    source = session.participants.source_endpoint_id
    target = selected.endpoint_id
    if (not source or not target or source == target or client is not selected.client
            or leg.endpoint_id != target or session.legs.get(leg.leg_id) is not leg
            or not any(g.leg.endpoint_id == source and session.legs.get(g.leg.leg_id) is g.leg
                       for g in session.controllers.document_grants)):
        return ()
    if not any(isinstance(other, OutboundLeg) and other is not selected
               and other.endpoint_id == target and other.client.awaiting_initial_response
               for other in dial.attempts):
        return ()
    claims = tuple(r for r in session.resources if isinstance(r.value, EndpointClaimReceipt)
                   and r.value.session is session and r.value.retained)
    if (len(claims) != 2 or {r.value.endpoint_id for r in claims} != {source, target}
            or any(r.value.phase is not EndpointClaimPhase.ACTIVE for r in claims)):
        return ()
    return claims


@dataclass(slots=True)
class _EndpointTerminationHandler:
    """Terminate one call generation through its sole cleanup owner."""

    hass: HomeAssistant

    async def handle(
        self,
        call_id: str,
        reason: str = "remote_hangup",
    ) -> None:
        """Translate transport termination into the shared terminal path."""

        registry = call_registry(self.hass)
        source = registry.resolve_session_id(call_id)
        session = registry.sessions.get(source)
        leg = session.legs.get(call_id) if session is not None else None
        if session is not None and call_id in session.retired_signaling_ids:
            return
        if session is not None and call_id != session.call_id and leg is None:
            return
        if session is None or not session.live:
            return
        outcome = parse_sip_terminal(reason,
            initiator=TerminationInitiator.REMOTE_PEER, call_id=call_id)
        await self.terminate(
            call_id, outcome.intent,
            preparation=prepare_sip_termination(self.hass, session, outcome.intent,
                observation=outcome.observation),
        )

    async def terminate(
        self,
        call_id: str,
        intent: TerminationIntent,
        *, generation: int | None = None, preparation: TerminationPreparation | None = None,
    ) -> bool:
        """Claim, signal, drain and project one call exactly once."""

        claimed = self._claim(call_id, intent, generation=generation, preparation=preparation)
        if claimed is None:
            return False
        await self._drain(*claimed, intent)
        return True

    def request(self, call_id: str, intent: TerminationIntent, *, generation: int | None = None,
                preparation: TerminationPreparation | None = None) -> bool:
        """Claim immediately and let the runtime drain from a sync callback."""

        claimed = self._claim(call_id, intent, generation=generation, preparation=preparation)
        if claimed is None:
            return False
        create_runtime_task(self.hass, self._drain(*claimed, intent))
        return True

    def _claim(self, call_id: str, intent: TerminationIntent, *, generation: int | None = None,
               preparation: TerminationPreparation | None = None):
        registry = call_registry(self.hass)
        session = registry.sessions.get(registry.resolve_session_id(call_id))
        if generation is not None and (session is None or session.generation != generation):
            return None
        leg = session.legs.get(call_id) if session is not None else None
        if (intent.initiator is TerminationInitiator.REMOTE_PEER
                and session is not None and call_id in session.retired_signaling_ids):
            return None
        if (intent.initiator is TerminationInitiator.REMOTE_PEER
                and session is not None and call_id != session.call_id and leg is None):
            return None
        if (intent.initiator is TerminationInitiator.REMOTE_PEER
                and leg is not None and leg.phase in {LegPhase.CLOSING, LegPhase.CLOSED}):
            return None
        departed = None
        if (intent.initiator is TerminationInitiator.REMOTE_PEER
                and intent.reason is TerminalReason.REMOTE_HANGUP):
            departed = _departed_caller(registry, session, leg, preparation)
        source_call_id, _ = registry.bridge_for(call_id)
        call_id = source_call_id or registry.resolve_session_id(call_id) or call_id
        if not registry.begin_termination(call_id, intent, preparation=preparation):
            _LOGGER.debug(
                "Ignoring duplicate SIP termination call_id=%s reason=%s",
                call_id,
                intent.reason,
            )
            return None
        # A losing INVITE can still be draining when the answered call ends.
        if session is not None and session.answer_committed and session.committed_state is not None:
            try:
                observer = integration_services(self.hass).get("phone_state")
                if observer is not None:
                    observer.terminating(session.committed_state)
            except Exception:
                _LOGGER.exception("Failed to publish terminating phone state")
        return call_id, registry, session.generation if session is not None else None, departed

    async def _drain(
        self,
        call_id,
        registry,
        generation,
        departed,
        intent: TerminationIntent,
    ) -> None:
        session = registry.get_session(call_id, generation=generation)
        if departed is not None:
            # The listener already retired the caller's dialog and answered
            # its BYE. Keep both media leases and the callee's reservation with
            # the terminating generation while its own BYE is retransmitted.
            leg, claim = departed
            try:
                if (session is claim.session and claim.retained
                        and session.legs.get(leg.leg_id) is leg):
                    if leg.media is not None:
                        leg.media.quiesce()
                    await claim.resource.close(intent.reason.value)
            finally:
                await registry.terminate_call_wait(call_id, intent=intent, generation=generation)
            return
        prepared = session.termination_preparation if session is not None else None
        if intent.reason is TerminalReason.LOCAL_HANGUP and isinstance(prepared, SipTerminationPreparation):
            try:
                claims = _redial_pair(session, prepared)
            except Exception:
                _LOGGER.exception("Could not verify early redial eligibility")
                claims = ()
            if claims:
                prepared.bye_sent = asyncio.get_running_loop().create_future()
                barrier = registry.request_termination(call_id, intent, generation=generation)
                if barrier is not None and not session.cleanup_waits_for(asyncio.current_task()):
                    done, _ = await asyncio.wait((barrier, prepared.bye_sent),
                                                 return_when=asyncio.FIRST_COMPLETED)
                    if barrier not in done and not prepared.bye_sent.cancelled() and prepared.bye_sent.result():
                        # Keep physical ports and late responses with the old generation.
                        for resource in claims:
                            await resource.close(intent.reason.value)
                        prepared.redial_endpoint_id = session.participants.source_endpoint_id
                        return
        await registry.terminate_call_wait(call_id, intent=intent, generation=generation)

    async def terminate_reason(
        self,
        call_id: str,
        reason: TerminalReason,
        initiator: TerminationInitiator = TerminationInitiator.INTERNAL,
        *, detail: str = "", generation: int | None = None,
    ) -> bool:
        """Terminate from a reason when no special SIP disposition is needed."""

        return await self.terminate(
            call_id,
            TerminationIntent(reason, initiator=initiator, detail=detail),
            generation=generation,
        )


def EndpointTerminationHandler(hass: HomeAssistant) -> _EndpointTerminationHandler:
    """Return the sole termination service owned by the active PBX runtime."""

    runtime = call_runtime_artifacts(hass)
    service = getattr(runtime, "_termination_service", None)
    if not isinstance(service, _EndpointTerminationHandler):
        service = _EndpointTerminationHandler(hass)
        runtime._termination_service = service
    return service
