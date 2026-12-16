# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Pending terminal offers and the participation each admitted offer owns."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Protocol, TYPE_CHECKING

from .offers import LegCloseMode

if TYPE_CHECKING:
    from ..call.session import CallLeg, CallSession
    from ..call.application_receipt import ApplicationCommitReceipt
    from .dial_attempt import DialAdoption, DialAttempt


class CommittedParticipants(Protocol):
    """The exact Call, legs and media tokens the winning offer may adopt."""

    @property
    def session(self) -> CallSession: ...
    @property
    def participants(self) -> tuple[CallLeg, ...]: ...
    @property
    def attachments(self) -> tuple[object, ...]: ...
    def require_current(self) -> None: ...


class ControlledOffer(Protocol):
    @property
    def leg(self) -> object: ...

    @property
    def completion(self) -> asyncio.Future[DialAdoption | None]: ...

    def current_participant(self, session: CallSession) -> CallLeg | None: ...
    def release_slot(self) -> None: ...
    async def close(self, mode: LegCloseMode) -> None: ...


class OfferedContact(Protocol):
    """The account and exact captured Leg of one driver-prepared contact."""

    @property
    def endpoint_id(self) -> str: ...
    @property
    def retirement(self) -> CapturedContact: ...


class CapturedContact(Protocol):
    @property
    def participant(self) -> CallLeg | None: ...


class OfferInventory(Protocol):
    """The operations used by Dial independently of the installed offer driver."""

    def bind(self, dial: DialAttempt) -> None: ...
    def captured(self, session: CallSession) -> Iterator[CallLeg]: ...
    def for_payload(self, payload: object) -> ControlledOffer | None: ...
    def active_offers(self) -> Iterable[ControlledOffer]: ...


class DialOffers[Offer: ControlledOffer]:
    """Inventory of externally answered offers on the common Dial."""

    def __init__(self) -> None:
        self.pending: dict[str, Offer] = {}
        self._dial: DialAttempt | None = None

    @property
    def dial(self) -> DialAttempt:
        if self._dial is None:
            raise RuntimeError("The offers have not been admitted to a Dial")
        return self._dial

    def bind(self, dial: DialAttempt) -> None:
        if self._dial is not None:
            raise RuntimeError("These offers have already been admitted to a Dial")
        self._dial = dial

    def active_offers(self) -> Iterable[Offer]:
        return self.pending.values()

    def captured(self, session: CallSession) -> Iterator[CallLeg]:
        for offer in self.pending.values():
            participant = offer.current_participant(session)
            if participant is not None:
                yield participant

    def for_payload(self, payload: object) -> Offer | None:
        return next((offer for offer in self.pending.values() if offer.leg is payload), None)

@dataclass(frozen=True, slots=True)
class AdmittedCandidate:
    """A permanent participant and the media work captured for its adoption."""

    leg: CallLeg
    name: str
    bind_connection: Callable[[CommittedParticipants], Callable[[], None] | None] | None = None
    bind_application: Callable[[ApplicationCommitReceipt], Callable[[], None] | None] | None = None
    release_after_application: Callable[[], None] | None = None
    drain_after_connection: Callable[[], Awaitable[None]] | None = None
