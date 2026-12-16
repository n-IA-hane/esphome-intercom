# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Revocable receipt for an installed application and its exact Call resources."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .operations import CallOperation, InitialRouteIdentity, OperationRevoked

if TYPE_CHECKING:
    from .application import ApplicationAttachment
    from .control import CallControl
    from .session import CallSession, ManagedResource, SessionTerminationResult
    from .termination import TerminationIntent, TerminationPreparation


@dataclass(frozen=True, slots=True)
class ApplicationCommitReceipt:
    """Revocable identity of one committed application attachment.

    The receipt is captured inside publication, before retired resources are
    drained. A late failure may terminate only this exact attachment; a newer
    application may reuse the call ID, generation and even media object safely.
    """

    session: CallSession
    control: CallControl
    application: ApplicationAttachment
    media: object | None
    resources: tuple[tuple[ManagedResource, object], ...]
    route_token: CallOperation | InitialRouteIdentity | None = None

    @classmethod
    def capture(cls, session: CallSession, application: ApplicationAttachment, *,
                media: object | None = None) -> ApplicationCommitReceipt:
        session.ensure_live()
        control = session.control
        if control.application is not application or application.session is not session:
            raise OperationRevoked("The application did not acquire this call")
        attached_media = application.media
        if media is not None and attached_media is not media:
            raise OperationRevoked("The application did not acquire the prepared media")
        resource_name = application.resource_name
        application_resources = tuple(resource for resource in session.resources
            if resource.value is application and (not resource_name or resource.name == resource_name))
        if len(application_resources) != 1:
            raise OperationRevoked("The application must own one exact managed resource")
        resources: tuple[tuple[ManagedResource, object], ...] = ((application_resources[0], application),)
        if attached_media is not None:
            resources += tuple((resource, attached_media) for resource in session.resources
                               if resource.value is attached_media)
        return cls(session, control, application, attached_media, resources,
                   session.artifacts.route_token)

    def _owns_attachment(self) -> bool:
        session = self.session
        registry = session.state_runtime
        return bool(
            session.live
            and not session.absorbed_into_call_id
            and (registry is None or registry.get_session(
                session.call_id, generation=session.generation
            ) is session)
            and session.control is self.control
            and self.control.application is self.application
            and self.application.session is session
            and self.application.media is self.media
            and all(any(current is captured for current in session.resources)
                    and captured.value is value for captured, value in self.resources)
        )

    @property
    def current(self) -> bool:
        route = self.session.artifacts.route_token
        # Media can remain attached as a fallback while a new route prepares.
        # A late application completion cannot terminate that admitted work.
        # Failure releases the route; successful cutover replaces control.
        return self._owns_attachment() and not (
            route is not None and route is not self.route_token and route.current)

    def require_retained_for(
        self, route_token: CallOperation | InitialRouteIdentity | None
    ) -> None:
        """Allow only this admitted route to borrow its retained source media.

        This grants no terminal rights to the application's old completion.
        The route cannot reconstruct a capability from a call ID or label.
        """
        if (not isinstance(route_token, CallOperation)
                or route_token.executor is not self.session.executor
                or route_token.scope != "route" or route_token.control is not self.control
                or route_token is not self.session.artifacts.route_token
                or not route_token.current or not self._owns_attachment()):
            raise OperationRevoked("The retained application source is not owned by this route")

    def require_current(self) -> None:
        if not self.current:
            raise OperationRevoked("The committed application attachment was superseded")

    def terminate_if_current(self, intent: TerminationIntent, *,
                             preparation: TerminationPreparation | None = None) -> asyncio.Task[SessionTerminationResult] | None:
        """Claim termination synchronously before scheduling any cleanup I/O."""
        if not self.current:
            return None
        return self.session.start_termination(intent, preparation=preparation)
