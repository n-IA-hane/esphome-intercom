"""Remote SIP endpoint termination with one teardown owner."""

from __future__ import annotations

from dataclasses import dataclass
import logging

from homeassistant.core import HomeAssistant

from .endpoint_lifecycle import (
    call_registry,
    create_runtime_task,
    project_session_termination,
)
from .endpoint_session import (
    LegPhase,
    SipTerminationDisposition,
    TerminationInitiator,
    TerminationIntent,
)
from .runtime_data import call_runtime_artifacts
from .fsm import TerminalReason
_LOGGER = logging.getLogger(__name__)

__all__ = ["EndpointTerminationHandler", "project_session_termination"]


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
        # A second inbound dialog may be the callee of a joined call. Its BYE
        # retires that dialog at the listener, but the original caller still
        # needs its own BYE from the session's normal signaling owner.
        signal_source = source != call_id and leg is not None and leg.dialog is None
        await self.terminate(
            call_id,
            TerminationIntent.from_external(
                reason,
                initiator=TerminationInitiator.REMOTE_PEER,
                sip_disposition=SipTerminationDisposition.AUTO if signal_source else SipTerminationDisposition.NONE,
            ),
        )

    async def terminate(
        self,
        call_id: str,
        intent: TerminationIntent,
        *, generation: int | None = None,
    ) -> bool:
        """Claim, signal, drain and project one call exactly once."""

        claimed = self._claim(call_id, intent, generation=generation)
        if claimed is None:
            return False
        await self._drain(*claimed, intent)
        return True

    def request(self, call_id: str, intent: TerminationIntent, *, generation: int | None = None) -> bool:
        """Claim immediately and let the runtime drain from a sync callback."""

        claimed = self._claim(call_id, intent, generation=generation)
        if claimed is None:
            return False
        create_runtime_task(self.hass, self._drain(*claimed, intent))
        return True

    def request_reason(
        self,
        call_id: str,
        reason: TerminalReason,
        initiator: TerminationInitiator = TerminationInitiator.INTERNAL,
        *, detail: str = "", generation: int | None = None,
    ) -> bool:
        """Request termination without exposing intent construction to callers."""

        return self.request(
            call_id,
            TerminationIntent(reason, initiator=initiator, detail=detail),
            generation=generation,
        )

    def _claim(self, call_id: str, intent: TerminationIntent, *, generation: int | None = None):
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
        source_call_id, _ = registry.bridge_for(call_id)
        call_id = source_call_id or registry.resolve_session_id(call_id) or call_id
        if not registry.begin_termination(call_id, intent):
            _LOGGER.debug(
                "Ignoring duplicate SIP termination call_id=%s reason=%s",
                call_id,
                intent.reason,
            )
            return None
        return call_id, registry, session.generation if session is not None else None

    async def _drain(
        self,
        call_id,
        registry,
        generation,
        intent: TerminationIntent,
    ) -> None:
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
