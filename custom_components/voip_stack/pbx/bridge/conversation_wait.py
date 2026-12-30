# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Choose one waiting source on a committed two-party conversation."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..call.leg_driver import LegDriver
    from ..call.media_receipt import HoldReceipt
    from ..call.session import CallLeg, CallSession


class ConversationWait:
    """Keep hold and transfer lifetimes separate on one exact relay."""

    def __init__(self, left: object, right: object, select: Callable[[object | None, str, str], None],
                 feed: Callable[[object, bytes], None]) -> None:
        self._feed = feed
        self._ports = (left, right)
        self._select = select
        self._holding = [False, False]
        self._ringing: tuple[object, str, str] | None = None

    def port_of(self, leg: CallLeg) -> object | None:
        for port in self._ports:
            if ((leg.media is not None and leg.media.audio is port)
                    or any(item is port for item in leg.media_ports)):
                return port
        return None

    def _restore(self) -> None:
        left_holds, right_holds = self._holding
        if self._ringing is not None:
            port, kind, country = self._ringing
            # A transfer may replace the hold cue with ringing. It cannot
            # reconnect the referring phone's microphone.
            if kind == "ringback" and (left_holds or right_holds):
                kind = "held_ringback"
            self._select(port, kind, country)
        elif left_holds == right_holds:
            self._select(None, "", "")
        else:
            left, right = self._ports
            self._select(right if left_holds else left, "hold", "")

    def holding(self, port: object) -> bool:
        """Only hold requested on this leg, independent of the other leg's SDP."""
        return self._holding[0 if self._ports[0] is port else 1]

    def hold(self, port: object, enabled: bool) -> None:
        side = 0 if self._ports[0] is port else 1
        if self._holding[side] == enabled:
            return
        self._holding[side] = enabled
        self._restore()

    def ring(self, port: object, country: str, *, kind: str = "ringback") -> Callable[[], None]:
        token = self._ringing = (port, kind, country)
        self._restore()

        def stop() -> None:
            if self._ringing is token:
                self._ringing = None
                self._restore()

        return stop

    async def transfer_failed(self, departing: object) -> None:
        """Only the retained listener can still hear a failure indication."""
        from ...core.waiting_tone import TRANSFER_FAILURE_SECONDS

        left, right = self._ports
        stop = self.ring(right if departing is left else left, "", kind="busy")
        try:
            await asyncio.sleep(TRANSFER_FAILURE_SECONDS)
        finally:
            stop()

    def progress(self, port: object) -> tuple[Callable[[bytes], None], Callable[[], None]]:
        stop = self.ring(port, "", kind="progress")
        token = self._ringing

        def feed(pcm: bytes) -> None:
            if self._ringing is token:
                self._feed(port, pcm)

        return feed, stop


def _conversation(session: CallSession) -> ConversationWait | None:
    registry = session.state_runtime
    if (registry is None or not session.live or not session.answer_committed
            or session.control.application is not None):
        return None
    relay = registry.resource_for(session.call_id, "relay")
    waiting = getattr(relay, "waiting", None)
    if isinstance(waiting, ConversationWait):
        return waiting
    return None


def accepted_hold(receipt: HoldReceipt) -> None:
    """Only negotiated changes, never an initial one-way offer, initiate hold."""
    if not receipt.current:
        return
    waiting = _conversation(receipt.session)
    if waiting is not None and (port := waiting.port_of(receipt.leg)) is not None:
        accepted = receipt.accepted
        waiting.hold(port, accepted.local_hold_requested or accepted.remotely_held)


def start_transfer_ringback(session: CallSession, source: LegDriver, country: str) -> Callable[[], None] | None:
    """Only the retained participant of this exact connected call hears ringing."""
    waiting = _conversation(session)
    if waiting is not None and source.session is session and source.current():
        port = waiting.port_of(source.leg)
        if port is not None:
            return waiting.ring(port, country)
    return None


def transfer_progress(session: CallSession, source: LegDriver) -> tuple[Callable[[bytes], None], Callable[[], None]] | None:
    """Select the offered destination's audio only towards the retained caller."""
    waiting = _conversation(session)
    if waiting is not None and source.session is session and source.current():
        port = waiting.port_of(source.leg)
        if port is not None:
            return waiting.progress(port)
    return None


async def failed_transfer(session: CallSession, operator: CallLeg) -> None:
    """Use only the original bridge, never a later occupant of this account."""
    waiting = _conversation(session)
    if waiting is not None and (port := waiting.port_of(operator)) is not None:
        await waiting.transfer_failed(port)
