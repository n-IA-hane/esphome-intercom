# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Capture an unanswered SIP participant for the common membership cutover."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ...core.task_cleanup import async_wait_for_cleanup
from ...core.transactions import preserve
from ...pbx.call.participation import commit_leg_retirement
from ...pbx.call.phases import LegPhase
from ...pbx.call.claims import EndpointClaimSelection
from ...pbx.call.retirement import AfterRetirement, RetirementActions
from ...pbx.call.operations import OperationRevoked
from .calls import client_leg_for

if TYPE_CHECKING:
    from ...pbx.call.session import CallLeg, CallSession, SessionHandoff
    from ...pbx.runtime.registry import CallRegistry
    from .sip_client import SipCallClient


@dataclass(slots=True)
class PreparedDestinationRetirement:
    """Retire the captured pending INVITE without rebuilding its caller media.

    The membership transaction owns the detach. The existing CallLeg closer
    owns CANCEL, late success, ACK/BYE and the permanent transport. Resources
    belonging to other participants are never selected by a shared name.
    """

    registry: CallRegistry
    session: CallSession
    leg: CallLeg
    client: SipCallClient
    endpoint_id: str
    watcher: asyncio.Task[object] | None
    claim: EndpointClaimSelection
    committed: bool = False
    cleanup_task: asyncio.Task[None] | None = None
    _actions: RetirementActions = field(default_factory=RetirementActions, init=False)

    @classmethod
    def capture(
        cls,
        registry: CallRegistry,
        session: CallSession,
        wire_id: str,
        client: SipCallClient,
        endpoint_id: str,
    ) -> PreparedDestinationRetirement:
        """Select the exact live UAC leg before changing any membership."""
        leg = client_leg_for(registry, client, call_id=session.call_id)
        if leg is None or wire_id not in {leg.leg_id, leg.sip_call_id}:
            raise OperationRevoked("The previous ringing destination changed")
        watcher = leg.driver.lifetime_task if leg.driver is not None else None
        claim = EndpointClaimSelection.capture(session, endpoint_id)
        selected = cls(registry, session, leg, client, endpoint_id, watcher, claim)
        selected.validate()
        return selected

    @property
    def resource_name(self) -> str:
        """Identify the captured retirement inside this Call's inventory."""
        return f"retired_destination:{self.leg.leg_id}"

    def preserve_handoff(self, handoff: SessionHandoff) -> None:
        """Include admission state in the enclosing synchronous rollback."""
        handoff.preserve(self, "committed")

    def validate(self) -> CallSession:
        """Reject an answered, moved, closing or superseded selection."""
        if (
            self.committed
            or not self.session.live
            or self.registry.get_session(
                self.session.call_id, generation=self.session.generation
            ) is not self.session
            or self.session.legs.get(self.leg.leg_id) is not self.leg
            or self.leg.phase in {LegPhase.CLOSING, LegPhase.CLOSED}
            or self.leg.dialog is not self.client
            or self.client.dialog is not None
        ):
            raise OperationRevoked("The previous ringing destination changed")
        self.claim.require_current()
        return self.session

    def commit(self) -> CallLeg:
        """Detach through the same inventory owner as established SIP legs."""
        self.validate()
        preserve(self, "committed")
        commit_leg_retirement(
            self.registry,
            self.session,
            self.leg,
            self,
            name=self.resource_name,
            closer=self.close,
        )
        if self.registry.bridge_link_for(self.session.call_id) == self.leg.leg_id:
            self.registry.forget_bridge_link(self.session.call_id)
        self.claim.release()
        self.committed = True
        return self.leg

    def retire(self, *, after: AfterRetirement | None = None) -> None:
        """Schedule the captured drain only after publication succeeds."""
        if not self.committed:
            raise RuntimeError("The destination retirement has not committed")
        self._actions.add(after)
        self.finalize()

    def finalize(self) -> asyncio.Task[None]:
        """Return the one Call-owned drain, including its real failures."""
        if not self.committed:
            raise RuntimeError("The destination retirement has not committed")
        if self.cleanup_task is None:
            watcher = self.watcher
            if watcher is not None:
                if self.session.live:
                    self.session.release_task(watcher)
                if not watcher.done():
                    watcher.cancel()
            self.cleanup_task = self.session.create_cleanup_task(
                self._actions.run(self._drain), name=f"retired-sip-destination:{self.leg.leg_id}:{id(self):x}"
            )
        return self.cleanup_task

    async def close(self, reason: str) -> None:
        """Join captured retirement even when terminal cleanup starts first."""
        if self.committed:
            await async_wait_for_cleanup(self.finalize())

    async def _drain(self) -> None:
        failures: list[BaseException] = []
        try:
            # Closing the Leg must proceed even if its cancelled observer
            # fails. No source-side staging allocation belongs to this drain.
            try:
                await self.leg.close("picked_up")
            except BaseException as error:
                failures.append(error)
            if self.watcher is not None:
                try:
                    await self.watcher
                except asyncio.CancelledError:
                    pass
                except BaseException as error:
                    failures.append(error)
        finally:
            if self.session.live:
                self.session.release_resource(self.resource_name, value=self)
        if failures:
            raise BaseExceptionGroup("Pending SIP retirement failed", failures)
