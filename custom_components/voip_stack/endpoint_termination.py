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
        if session is not None and call_id != session.call_id and leg is None:
            return
        retired = next((resource.value for resource in getattr(session, "resources", ())
            if resource.name == f"retired_destination:{call_id}"), None)
        owns_retirement = getattr(retired, "owns_retired_uas", None)
        if callable(owns_retirement) and owns_retirement(session, call_id):
            return
        # A second inbound dialog may be the callee of a joined call. Its BYE
        # retires that dialog at the listener, but the original caller still
        # needs its own BYE from the session's normal signaling owner.
        signal_source = source != call_id and leg is not None and leg.dialog is None
        await self.terminate(
            call_id,
            TerminationIntent(
                reason,
                initiator=TerminationInitiator.REMOTE_PEER,
                sip_disposition=SipTerminationDisposition.AUTO if signal_source else SipTerminationDisposition.NONE,
            ),
        )

    async def terminate(
        self,
        call_id: str,
        intent: TerminationIntent,
    ) -> bool:
        """Claim, signal, drain and project one call exactly once."""

        claimed = self._claim(call_id, intent)
        if claimed is None:
            return False
        await self._drain(*claimed, intent)
        return True

    def request(self, call_id: str, intent: TerminationIntent) -> bool:
        """Claim immediately and let the runtime drain from a sync callback."""

        claimed = self._claim(call_id, intent)
        if claimed is None:
            return False
        create_runtime_task(self.hass, self._drain(*claimed, intent))
        return True

    def request_reason(
        self,
        call_id: str,
        reason: str,
        initiator: TerminationInitiator = TerminationInitiator.INTERNAL,
    ) -> bool:
        """Request termination without exposing intent construction to callers."""

        return self.request(
            call_id,
            TerminationIntent(reason, initiator=initiator),
        )

    def _claim(self, call_id: str, intent: TerminationIntent):
        registry = call_registry(self.hass)
        session = registry.sessions.get(registry.resolve_session_id(call_id))
        leg = session.legs.get(call_id) if session is not None else None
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
        return call_id, registry

    async def _drain(
        self,
        call_id,
        registry,
        intent: TerminationIntent,
    ) -> None:
        await registry.terminate_call_wait(call_id, intent=intent)

    async def terminate_reason(
        self,
        call_id: str,
        reason: str,
        initiator: TerminationInitiator = TerminationInitiator.INTERNAL,
    ) -> bool:
        """Terminate from a reason when no special SIP disposition is needed."""

        return await self.terminate(
            call_id,
            TerminationIntent(reason, initiator=initiator),
        )


def EndpointTerminationHandler(hass: HomeAssistant) -> _EndpointTerminationHandler:
    """Return the sole termination service owned by the active PBX runtime."""

    runtime = call_runtime_artifacts(hass)
    service = getattr(runtime, "_termination_service", None)
    if not isinstance(service, _EndpointTerminationHandler):
        service = _EndpointTerminationHandler(hass)
        runtime._termination_service = service
    return service
