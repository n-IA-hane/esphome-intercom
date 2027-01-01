# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Resources and cancellation-safe cleanup for outbound SIP dial attempts."""

from __future__ import annotations

import asyncio
from builtins import BaseExceptionGroup
from dataclasses import dataclass, field
from typing import Any, TYPE_CHECKING

from ...pbx.call.route_selection import DestinationSelection
from .session_cleanup import async_cleanup_sip_runtime
from ...core.task_cleanup import async_wait_for_cleanup, run_cleanup
from ...core.task_runtime import create_deferred_task
from ...pbx.dial.participations import AdmittedCandidate

if TYPE_CHECKING:
    from ...pbx.dial.dial_attempt import DialAttempt
    from ...pbx.call.claims import EndpointClaimReceipt
    from ...pbx.call.session import CallLeg, CallSession
    from ...core.media.ports import RtpPortReservation
    from .outbound_dial import OutboundDial
    from .sip_client import SipCallClient
    from .sip_video_relay import SipVideoRtpRelay


@dataclass(slots=True)
class OutboundRetirement:
    """The retained physical owner and shared drain of one SIP candidate."""

    participant: CallLeg | None = None
    signaling_task: asyncio.Task[None] | None = None
    drain_task: asyncio.Task[None] | None = None


@dataclass(slots=True)
class OutboundLeg:
    """One physical SIP candidate in a dial fork."""

    member: str
    uri: object
    client: SipCallClient
    ports: RtpPortReservation
    bridge_to_softphone: bool = False
    endpoint_id: str = ""
    candidate_id: str = ""
    tier: int = 0
    order: int = 0
    video_relay: SipVideoRtpRelay | None = None
    video_failure_reason: str = ""
    trunk_id: str = ""
    pickup: bool = False
    redirect_path: tuple[str, ...] = ()
    redirect_pending: bool = False
    dial_attempt: OutboundDial | None = None
    selection: DestinationSelection | None = None
    offer_progress: Any = None
    retirement: OutboundRetirement = field(default_factory=OutboundRetirement,
        repr=False, compare=False)
    target_display_name: str | None = None
    claim_receipt: EndpointClaimReceipt | None = None

    def capture_participant(self, session: CallSession) -> CallLeg | None:
        """Keep the original participant once its exact client has been published."""
        if self.retirement.participant is None:
            current = session.legs.get(self.client.dialog_ids.call_id)
            if current is not None and current.dialog is self.client:
                self.retirement.participant = current
        return self.retirement.participant

    def admitted_candidate(self, dial: DialAttempt, *, present=None) -> AdmittedCandidate | None:
        """Capture the current dialog leg, its provisional progress and its port lease."""
        from .calls import client_leg_for
        from .dialog_observations import connected_display_name

        leg = client_leg_for(dial.session.state_runtime, self.client, call_id=dial.session.call_id)
        if leg is None or leg.driver is None:
            return None
        # The line echoes the digits of a linked number. Its owner is the public name.
        name = DestinationSelection.shown_target(leg.selection, self.member)
        if present is not None and name == self.member:
            name = present(self.client.connected_party, fallback=self.member,
                           display_name=connected_display_name(self.client))

        async def drain() -> None:
            try:
                await async_retire_outbound_offer(self)
            finally:
                self.ports.release()

        return AdmittedCandidate(leg, name, release_after_application=self.ports.release,
                                 drain_after_connection=drain)


def sip_candidate_id(leg: OutboundLeg) -> str:
    """Use the SIP dialog identity when the route has no explicit candidate ID."""
    return leg.candidate_id or f"sip:{leg.client.dialog_ids.call_id}"


async def async_close_outbound_leg(
    attempt: OutboundLeg,
    *,
    cancel: bool = False,
    bye_or_cancel: bool = False,
) -> None:
    """Terminate and fully release one outbound dial leg."""

    retirement = attempt.retirement
    if retirement.signaling_task is not None:
        await async_wait_for_cleanup(retirement.signaling_task)
        return

    # A late waiter never re-reads a candidate's current transport fields.
    # Snapshot copies made by a projected leg share this retirement receipt.
    client, ports = attempt.client, attempt.ports
    relay, progress = attempt.video_relay, attempt.offer_progress

    async def cleanup() -> None:
        errors: list[BaseException] = []
        try:
            if progress is not None:
                if attempt.offer_progress is progress:
                    attempt.offer_progress = None
                await progress.close()
        except BaseException as error:
            errors.append(error)
        try:
            await async_cleanup_sip_runtime(
                client=client,
                terminate_client=bool(cancel or bye_or_cancel),
                propagate_errors=True,
            )
        except BaseException as error:
            errors.append(error)
        try:
            if relay is not None:
                try:
                    await relay.stop()
                finally:
                    if attempt.video_relay is relay:
                        attempt.video_relay = None
        except BaseException as error:
            errors.append(error)
        try:
            # Late final responses may still produce RTP during signaling
            # teardown. Releasing earlier could route that RTP into a new
            # unrelated call using the same bounded pool.
            ports.release()
        except BaseException as error:
            errors.append(error)
        if errors:
            if len(errors) == 1:
                raise errors[0]
            raise BaseExceptionGroup("Outbound candidate cleanup failed", errors)

    retirement.signaling_task = create_deferred_task(
        cleanup(),
        name=f"voip-outbound-leg-close-{client.dialog_ids.call_id}",
    )
    await async_wait_for_cleanup(retirement.signaling_task)


async def async_retire_outbound_offer(attempt: OutboundLeg) -> None:
    """Drain the exact provisional consumer after loss or final replacement."""
    captured, attempt.offer_progress = attempt.offer_progress, None
    if captured is not None:
        await captured.close()


def retire_unclaimed_offers(registry, call_id: str, offers):
    """Capture a route's own attempts; a moved or newly bridged leg survives."""
    from .calls import client_leg_for, sip_client_for

    attempts = tuple(offers)

    async def drain(still_current: bool) -> None:
        connected = sip_client_for(registry, registry.bridge_for(call_id)[1])
        session = registry.get_session(call_id)
        abandoned = []
        for attempt in attempts:
            if attempt.client is connected:
                continue
            leg = client_leg_for(registry, attempt.client)
            if leg is None or (
                still_current and session is not None and session.legs.get(leg.leg_id) is leg
            ):
                abandoned.append(attempt)
        await async_cleanup_outbound_attempts([], abandoned)

    return drain


async def async_cleanup_outbound_attempts(
    tasks: list[asyncio.Task],
    attempts: list[OutboundLeg],
) -> None:
    """Cancel a fork and close every unsuccessful physical candidate."""

    async def cleanup() -> None:
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if attempts:
            results = await asyncio.gather(
                *(
                    async_close_outbound_leg(attempt, bye_or_cancel=True)
                    for attempt in attempts
                ),
                return_exceptions=True,
            )

            failures = [result for result in results if isinstance(result, BaseException)]
            if failures:
                raise BaseExceptionGroup("Outgoing offer retirement failed", failures)

    await run_cleanup(cleanup, name="voip-outbound-attempt-cleanup")
