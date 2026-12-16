# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""The current, revocable authority to change one call's participants.

The legacy owner name is descriptive. Operations resolve the actual retained
participants and their drivers; changing a label does not select a SIP role or
a media topology. A synchronous handoff installs a successor authority and can
restore this exact object if publication fails.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .application import ApplicationHost
    from .session import CallLeg, CallSession
    from .operations import CallOperation


class CallControl:
    __slots__ = ("session", "name", "application")

    def __init__(self, session: CallSession, name: str = "") -> None:
        self.session = session
        self.name = str(name)
        self.application: ApplicationHost | None = None

    def require_current(self) -> None:
        """Reject an operation whose captured authority no longer owns the Call."""
        if (self.session.control is not self or not self.session.live
                or self.session.absorbed_into_call_id):
            raise RuntimeError("The call control changed before the operation completed")

    def admit_route(self) -> CallOperation:
        """Revoke previous routing work after a new operation wins admission.

        Its consumable decision window can disappear before media commits.
        This lease therefore survives pending-route consumption; child windows
        within the same operation do not renew it.
        """
        self.require_current()
        token = self.session.executor.admit("route", scope="route", replace=True)
        self.session.artifacts.route_token = token
        return token

    def bind_application(self, application: ApplicationHost) -> None:
        """Publish the concrete application, rather than a name lookup contract."""
        self.require_current()
        if application.session is not self.session:
            raise RuntimeError("The application belongs to another call")
        self.session.install_application_control(application)

    def require_application(self, application: ApplicationHost) -> None:
        """Require the exact installed host before an application operation."""
        self.require_current()
        if self.application is not application:
            raise RuntimeError("The application no longer controls this call")

    def ringing_participants(self, endpoint_id: str = "") -> tuple[CallLeg, ...]:
        """Read the participants still offered a call, even after caller answer."""
        from .phases import LegPhase
        self.require_current()
        return tuple(leg for leg in self.session.legs.values()
            if leg.phase is LegPhase.RINGING
            and (not endpoint_id or leg.endpoint_id == endpoint_id))

    def routing_task(self) -> asyncio.Task[object] | None:
        """Return this call's active route operation, independent of its label."""
        self.require_current()
        task = self.session.named_tasks.get("forward")
        return task if task is not None and not task.done() else None
