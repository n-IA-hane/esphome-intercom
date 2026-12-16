# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Accepted media facts and the exact installed revision of one Call Leg."""

from __future__ import annotations

from collections.abc import Awaitable
from dataclasses import dataclass, replace
from typing import Protocol, TYPE_CHECKING
from weakref import ReferenceType, ref

if TYPE_CHECKING:
    from .control import CallControl
    from .leg_driver import CapturedParticipantResources, LegDriver
    from .media import AcceptedLegMedia
    from .session import CallLeg, CallSession


class HoldMediaRevision(Protocol):
    """One driver's prepared media revision, including its exact resources."""

    @property
    def accepted(self) -> AcceptedLegMedia:
        """Facts translated from the entire accepted driver contract."""
        ...

    @property
    def applied_current(self) -> bool:
        """Whether the exact applied contract still owns its physical media."""
        ...

    def validate(self) -> None:
        """Validate the captured previous physical revision before applying."""
        ...

    def discard(self) -> Awaitable[None] | None:
        """Release this preparation without undoing an accepted wire contract."""
        ...

    async def retire(self) -> None:
        """Drain only predecessor resources captured by this preparation."""
        ...


@dataclass(frozen=True, slots=True, weakref_slot=True)
class HoldReceipt:
    """Exact committed revision; labels and equal facts cannot renew it."""

    session: CallSession
    leg: CallLeg
    driver: LegDriver
    control: CallControl
    resources: CapturedParticipantResources
    accepted: AcceptedLegMedia
    _previous: ReferenceType[HoldReceipt] | None
    revision: HoldMediaRevision

    @property
    def previous(self) -> HoldReceipt | None:
        """Read the expected predecessor without retaining a revision history."""
        return self._previous() if self._previous is not None else None

    @property
    def current(self) -> bool:
        """Check participant, control and physical revision without a lookup."""
        return (
            self.session.live
            and not self.session.absorbed_into_call_id
            and self.session.control is self.control
            and self.driver.session is self.session
            and self.driver.leg is self.leg
            and self.leg.driver is self.driver
            and self.driver.current()
            and self.resources.current
            and self.leg.accepted_media_receipt is self
            and self.revision.applied_current
        )

    def retain_after_connection(self, session: CallSession) -> None:
        """Rebind this continuously installed revision to the new conversation control."""
        if (self.driver.session is not session or not self.driver.current()
                or self.leg.accepted_media_receipt is not self
                or not self.resources.current or not self.revision.applied_current):
            return
        successor = replace(self, session=session, control=session.control, _previous=ref(self))
        self.leg.install_accepted_media(successor)
