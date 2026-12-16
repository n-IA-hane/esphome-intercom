# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Admission and rollback of a pending permanent participation."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import TYPE_CHECKING

from .session import CallLeg, CallSession

if TYPE_CHECKING:
    from .leg_driver import LegDriver
    from .registry import CallRegistryOperations


def stage_participation(session: CallSession, leg: CallLeg) -> LegDriver:
    """Own a pending leg without making its wire ID a command alias yet."""
    session.ensure_live()
    registry = session.state_runtime
    if registry is None:
        raise RuntimeError("The participation Call has no operational runtime")
    if leg.leg_id in registry.leg_index or leg.leg_id in session.legs:
        raise RuntimeError("The incoming participation identity is already in use")
    session.add_leg(leg)
    try:
        factory = registry.leg_driver_factory
        if factory is None:
            raise RuntimeError("The PBX has no composed participation driver")
        driver = factory(session, leg)
        if driver is None:
            raise TypeError("A leg driver cannot be empty")
        return leg.bind_driver(driver)
    except BaseException:
        session.release_leg(leg.leg_id)
        raise


async def discard_staged_participation(
    session: CallSession, leg: CallLeg, *, retain_for_termination: Callable[[], bool] | None = None,
) -> None:
    """Withdraw this unadopted leg without transferring a terminating owner.

    Once termination starts the Call keeps its inventory and joins this exact
    leg's existing close task. Rollback may join the same task, but cannot take
    the leg away from that drain or look up a successor by its wire identity.
    """
    registry = session.state_runtime
    if session.legs.get(leg.leg_id) is not leg:
        return
    if registry is None:
        raise RuntimeError("The participation Call has no operational runtime")
    if registry.leg_index.get(leg.leg_id) is not None:
        return
    if session.live and (retain_for_termination is None or not retain_for_termination()):
        registry.remove_leg(session.call_id, leg.leg_id)
    await leg.close("replacement_failed")


def commit_leg_retirement(registry: CallRegistryOperations, session: CallSession, leg: CallLeg, retirement: object, *,
                          name: str, closer: Callable[[str], Awaitable[None] | None]) -> None:
    """The sole synchronous owner of a detached participant's inventory."""
    from .session import CleanupStage
    if registry.get_session(session.call_id) is not session or not session.live:
        raise RuntimeError("The retiring call changed")
    if registry.remove_leg(session.call_id, leg.leg_id) is not leg:
        raise RuntimeError("The retiring participation changed")
    registry.detach_retired_leg_media(session, leg)
    grants = session.controllers.document_grants
    retained = tuple(grant for grant in grants if grant.leg is not leg)
    if retained != grants:
        session.set_controllers(replace(session.controllers, document_grants=retained))
    session.add_resource(name, retirement, closer, stage=CleanupStage.LEG)


def restore_leg_retirement(registry: CallRegistryOperations, session: CallSession, leg: CallLeg, retirement: object, *, name: str) -> None:
    """Undo a staged retirement only while its exact inventory survives."""
    if (registry.get_session(session.call_id) is not session or not session.live
            or leg.leg_id in session.legs
            or not any(item.name == name and item.value is retirement for item in session.resources)):
        raise RuntimeError("The retired participation no longer belongs to this transaction")
    session.release_resource(name, value=retirement)
    session.add_leg(leg)
    registry.leg_index[leg.leg_id] = session.call_id
    registry.restore_retired_leg_media(session, leg)
