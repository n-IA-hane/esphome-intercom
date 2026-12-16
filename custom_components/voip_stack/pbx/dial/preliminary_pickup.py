# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Admit or retire the exact preliminary ingress before the Dial adopts its participant."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from ...core.task_cleanup import async_wait_for_cleanup
from ..call.causes import TerminalReason
from ..call.leg_driver import LegDriver
from ..call.phases import LegPhase, SessionPhase
from ..call.termination import TerminationInitiator, TerminationIntent, TerminationPreparer
from .pickup_admission import PickupError, PickupRefusal
from ..call.registry import CallRegistryOperations


@dataclass(frozen=True, slots=True)
class PreliminaryPickupMedia:
    """An exact preadmitted driver and its technical media preparation."""

    driver: LegDriver
    prepare: Callable[[], None]


async def prepare_preliminary_pickup(
    registry: CallRegistryOperations,
    call_id: str,
    *,
    media: PreliminaryPickupMedia | None = None,
    media_pending: bool = False,
    prepare_termination: TerminationPreparer | None = None,
) -> LegDriver | None:
    """Admit an unused ingress occurrence without controlling a prior Call.

    A bare observation is retired before the picker enters another Call. An
    exact participant with already advertised media remains in its preliminary
    Call until the common connection atomically moves it at commit.
    """
    preliminary = registry.get_session(call_id)
    if preliminary is None:
        if media is not None or media_pending:
            raise PickupError("The preliminary pickup changed", PickupRefusal.BUSY)
        return None
    initial_key = ("initial", call_id)
    initial_window = (
        preliminary.phase is SessionPhase.CONNECTING
        and initial_key in preliminary.artifacts.routing_decisions
    )
    empty_observation = (
        preliminary.phase is SessionPhase.NEW
        and preliminary.observation_only
        and not preliminary.artifacts.routing_decisions
    )
    driver = media.driver if media is not None else None
    retained_participant = bool(
        driver is not None
        and preliminary.phase is SessionPhase.CONNECTING
        and set(preliminary.artifacts.routing_decisions) <= {initial_key}
        and driver.session is preliminary
        and len(preliminary.legs) == 1
        and preliminary.legs.get(driver.leg_id) is driver.leg
        and driver.leg.phase is LegPhase.INVITING
        and registry.leg_index.get(driver.leg_id) in {None, preliminary.call_id}
        and driver.current()
    )
    if (
        not preliminary.live
        or preliminary.absorbed_into_call_id
        or preliminary.call_id != call_id
        or not (initial_window or empty_observation or retained_participant)
        or preliminary.control.application is not None
        or preliminary.answer_committed
        or preliminary.endpoint_claims
        or preliminary.legs
        and not retained_participant
        or media_pending
        and not retained_participant
        or media is not None
        and not retained_participant
        or preliminary.resources
        or any(not task.done() for task in preliminary.tasks)
        or preliminary.artifacts.pending_route is not None
        or preliminary.artifacts.pending_invite is not None
    ):
        raise PickupError(
            "The preliminary pickup is already in use", PickupRefusal.BUSY
        )
    if media is not None:
        control = preliminary.control
        media.prepare()
        media.driver.require_current()
        if (
            preliminary.control is not control
            or preliminary.control.application is not None
            or preliminary.answer_committed
            or preliminary.endpoint_claims
            or preliminary.artifacts.pending_route is not None
            or preliminary.artifacts.pending_invite is not None
        ):
            raise PickupError("The preliminary pickup changed", PickupRefusal.BUSY)
        return media.driver

    intent = TerminationIntent(
        TerminalReason.FORWARDED, initiator=TerminationInitiator.ROUTING
    )
    preparation = (
        prepare_termination(preliminary, intent)
        if prepare_termination is not None
        else None
    )
    barrier = registry.request_termination(
        preliminary.call_id,
        intent,
        generation=preliminary.generation,
        preparation=preparation,
    )
    if barrier is not None:
        await async_wait_for_cleanup(barrier)
    if registry.get_session(call_id) is not None:
        raise PickupError("The preliminary pickup changed", PickupRefusal.BUSY)
    return None
