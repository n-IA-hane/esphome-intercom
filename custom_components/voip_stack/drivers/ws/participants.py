# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Resolve a document's permanent participation and bind its authenticated controller."""

from __future__ import annotations

from .frame_ports import document_audio_port


import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ...pbx.call.leg_driver import DriverCapability
from ...pbx.call.activity import CallActivityKind
from ...pbx.call.causes import TerminalReason
from ...pbx.call.observations import CallState
from ...pbx.call.phases import LegKind, LegPhase

if TYPE_CHECKING:
    from ...pbx.call.claims import EndpointClaimReceipt
    from ...pbx.call.facts import CallDocumentControllerGrant
    from ...pbx.call.facts import CallDocumentControllerBinding
    from ...pbx.call.session import CallLeg, CallSession
    from ...pbx.runtime.registry import CallRegistry


def owns_document(leg: CallLeg) -> bool:
    """Distinguish a document from a SIP call made through the same account."""
    if leg.dialog is not None:
        return False
    if leg.driver is not None:
        return DriverCapability.DOCUMENT_CONTROL in leg.driver.capabilities
    return leg.kind is LegKind.BROWSER


def find_document_participant(
    session: CallSession, endpoint_id: str, *, media_client_id: str = "", leg_id: str = "",
) -> CallLeg | None:
    """Return one live document, rejecting an ambiguous account with multiple outputs."""
    # A running media lease already knows its permanent leg. Resolve that
    # identity directly and still recheck ownership and revocation each time.
    if leg_id:
        leg = session.legs.get(leg_id)
        return (leg if leg is not None and leg.leg_id == leg_id
                and _matches_document(leg, endpoint_id, media_client_id) else None)
    selected = None
    for leg in session.legs.values():
        if _matches_document(leg, endpoint_id, media_client_id):
            if selected is not None:
                raise RuntimeError("The account has multiple active browser participants")
            selected = leg
    return selected


def _matches_document(leg: CallLeg, endpoint_id: str, media_client_id: str) -> bool:
    return (leg.endpoint_id == endpoint_id
            and (not media_client_id or leg.media_client_id == media_client_id)
            and leg.phase not in (LegPhase.CLOSING, LegPhase.CLOSED)
            and owns_document(leg))


def bind_document_controller(
    registry: CallRegistry, call_id: str, *, leg_id: str, document_id: str, user_id: str,
) -> CallDocumentControllerBinding:
    """Bind the authenticated principal to the exact admitted document output."""
    session = registry.control_session(str(call_id or "").strip())
    if session is None or not session.live:
        raise ValueError("The document call is not current")
    leg = session.legs.get(leg_id)
    if leg is None or not owns_document(leg):
        raise ValueError("The document does not own this live participation")
    return registry.bind_document_controller(session, leg, document_id=document_id, user_id=user_id)


def retire_document_offer(
    registry: CallRegistry, session: CallSession, leg: CallLeg, reason: str,
) -> None:
    """Retire the captured offer and its unused account media after withdrawal commits."""
    from ...core.transactions import after_commit
    from ...pbx.call.participation import commit_leg_retirement

    if (registry.get_session(session.call_id, generation=session.generation) is not session
            or not session.live or session.legs.get(leg.leg_id) is not leg or not owns_document(leg)):
        raise RuntimeError("The document offer is no longer owned")
    account_media = registry.get_leg_media(session.call_id, f"browser:{leg.endpoint_id}")
    if account_media is leg.media or any(
        current.media is account_media for current in session.legs.values()
    ):
        account_media = None

    async def close(close_reason: str) -> None:
        try:
            await leg.close(close_reason)
        finally:
            if account_media is not None:
                await account_media.close(close_reason)

    name = f"retired_document_offer:{leg.leg_id}:{id(leg)}"
    commit_leg_retirement(registry, session, leg, leg, name=name, closer=close)
    if account_media is not None:
        registry.detach_unowned_media(session, account_media)
    resource = next(item for item in session.resources if item.name == name and item.value is leg)

    async def drain() -> None:
        try:
            await resource.close(reason)
        finally:
            if session.live:
                session.release_resource(name, value=leg)

    def schedule() -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # Synchronous observations retain the closer for the terminal barrier.
            if document_audio_port(leg) is not None:
                document_audio_port(leg).quiesce()
        else:
            session.create_cleanup_task(drain(), name=name)

    after_commit(schedule)

def live_browser_sessions(registry: CallRegistry, endpoint_id: str) -> tuple[CallSession, ...]:
    """Find live calls with a currently claimed document on this account."""
    return tuple(
        session for session in registry.sessions.values()
        if session.live and endpoint_id in session.endpoint_claims
        and any(
            leg.endpoint_id == endpoint_id
            and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}
            and owns_document(leg)
            for leg in session.legs.values()
        )
    )

@dataclass(frozen=True, slots=True)
class DocumentRelease:
    """The exact registration, leg and grant that an answered application displaced."""

    claim: EndpointClaimReceipt
    leg: CallLeg
    grant: CallDocumentControllerGrant | None

    @classmethod
    def capture(cls, claim: EndpointClaimReceipt | None) -> DocumentRelease | None:
        if claim is None or not claim.current:
            return None
        leg = find_document_participant(claim.session, claim.endpoint_id)
        if leg is None:
            return None
        return cls(claim, leg, claim.session.controllers.document_grant_for(leg.leg_id))

    def release(self, cause: TerminalReason, *, destination: str = "") -> bool:
        if not isinstance(cause, TerminalReason):
            raise TypeError("A participant release requires a canonical cause")
        session = self.claim.session
        registry = session.state_runtime
        if (registry is None or not self.claim.current
                or session.legs.get(self.leg.leg_id) is not self.leg
                or session.controllers.document_grant_for(self.leg.leg_id) is not self.grant):
            return False
        with registry.state_operation():
            if not self.claim.release_if_current():
                return False
            registry.observe_leg(session.call_id, self.leg, role=self.leg.role,
                endpoint_id=self.claim.endpoint_id, state=CallState.CANCELLED, generation=session.generation)
            session.record_activity(CallActivityKind.PARTICIPANT_RELEASED,
                endpoint_id=self.claim.endpoint_id, cause=cause, destination=destination)
        return True
