# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Atomic membership changes over canonical participants and their drivers."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from ..call.phases import SessionPhase
from ..call.claims import EndpointClaimSelection
from .participation import select_participant
from ..call.origin import CallPermissions


if TYPE_CHECKING:
    from ..call.command_occurrence import CallCommandOccurrence
    from ..call.application import ApplicationAttachment, ApplicationMedia, PreparedApplication
    from ..call.termination import TerminationIntent
    from ..call.session import SessionHandoff
    from ..call.connection_ports import RetirableConnection
    from ..call.control import CallControl
    from ..call.session import CallLeg


class MembershipChange:
    """Retain one participation and retire its referring peer at commit.

    Preparation leaves the valid conversation and both participants intact.
    Drivers stage protocol-specific retirement; this transaction selects the
    participants once, publishes the membership once, and owns its aftermath.
    """

    def __init__(self, control: CallControl, operator: CallLeg, *,
                 transaction: asyncio.Future[object] | None = None, source_authority: CallCommandOccurrence | None = None) -> None:
        control.require_current()
        if control.session.phase not in {SessionPhase.ESTABLISHED, SessionPhase.HELD}:
            raise RuntimeError("A membership change requires an established conversation")
        self.source_authority = source_authority
        self.control, self.session = control, control.session
        registry = self.session.state_runtime
        if registry is None or registry.get_session(self.session.call_id) is not self.session:
            raise RuntimeError("The selected conversation is no longer registered")
        self.registry = registry
        self.operator = operator
        self.retained = select_participant(self.session, peer_of=operator.leg_id)
        retained_driver, departing_driver = self.retained.driver, operator.driver
        if retained_driver is None or departing_driver is None or self.session.legs.get(operator.leg_id) is not operator:
            raise RuntimeError("The selected participation no longer belongs to this conversation")
        self.source_driver, self.departing_driver = retained_driver, departing_driver
        self.retirement = departing_driver.prepare_retirement(transaction=transaction)
        self.previous_connection: RetirableConnection | None = self.registry.resource_for(self.session.call_id, "relay")
        self.previous_membership = tuple(self.session.legs.items())
        self.endpoint_id = operator.endpoint_id
        self.departing_claim = EndpointClaimSelection.capture(self.session, self.endpoint_id)
        self.retained_claim = EndpointClaimSelection.capture(self.session, self.retained.endpoint_id)
        self.departing_selection = operator.selection
        self.retained_endpoint = self.retained.endpoint_id
        self.caller = (self.session.caller if self.retained.role in {"caller", "source", "trunk"}
            or self.retained_endpoint == self.session.participants.source_endpoint_id else self.session.callee)
        self.committed = False

    def validate(self) -> None:
        self.control.require_current()
        if (self.committed
                or self.registry.resource_for(self.session.call_id, "relay") is not self.previous_connection
                or any(self.session.legs.get(key) is not leg for key, leg in self.previous_membership)):
            raise RuntimeError("The selected conversation changed before membership commit")
        self.departing_claim.require_current()
        self.retained_claim.require_current()
        self.retirement.validate()
        self.source_driver.require_current()

    def authorize_application(self, application: ApplicationAttachment, previous_control: CallControl) -> None:
        """Transfer this admitted capability within the application publication.

        The installer validates before binding its new control and invokes this
        method in the same synchronous transaction. No later result can acquire
        a capability merely by finding the same call ID or application name.
        """
        from ...core.transactions import preserve
        if (self.committed or self.control is not previous_control
                or previous_control.session is not self.session
                or application.session is not self.session
                or self.session.control.application is not application):
            raise RuntimeError("The membership admission cannot follow this application")
        preserve(self, "control")
        self.control = self.session.control
        self.validate()

    async def prepare(self, on_complete: Callable[[TerminationIntent], Awaitable[None]]) -> PreparedApplication[ApplicationMedia]:
        self.validate()
        # Both permanent drivers must settle their admitted negotiations before
        # a membership change retires either consumer. A departure can be the
        # participant whose accepted update is still awaiting publication.
        await self.departing_driver.acquire_source()
        self.validate()
        prepared = await self.source_driver.prepare_application(on_complete,
            validate_source=self.validate, caller=self.caller)
        try:
            self.validate()
            return prepared
        except BaseException:
            await prepared.rollback()
            raise

    def preserve(self, handoff: SessionHandoff) -> None:
        handoff.preserve(self, "committed")
        self.retirement.preserve_handoff(handoff)
        self.source_driver.preserve_membership(handoff)

    def publish(self, media: object) -> None:
        from ...core.transactions import preserve
        self.validate()
        preserve(self, "committed")
        permissions = CallPermissions.inherit(self.session)
        if self.endpoint_id:
            # Revoke the document while its exact participation is still
            # present. Retirement removes the leg and then its account claim.
            self.session.bind_media_owner(self.endpoint_id, "")
        self.retirement.commit()
        self.registry.forget_bridge_link(self.session.call_id)
        self.registry.observe_leg(self.session.call_id, self.retained,
            role="caller", endpoint_id=self.retained.endpoint_id, state="in_call",
            generation=self.session.generation)
        self.departing_claim.release()
        self.session.materialize()
        self.session.caller = self.caller
        self.session.set_routing(permissions=permissions)
        self.session.update_participants(source_endpoint_id=self.retained_endpoint,
            endpoint_id=self.retained_endpoint, dest_endpoint_id="", target_endpoint_id="",
            ring_endpoint_ids=())
        self.source_driver.publish_membership()
        self.committed = True

    def publish_departure(self, media: object, connected_party: str) -> None:
        from ..call.activity import CallActivityKind
        from ..call.causes import TerminalReason
        if self.endpoint_id:
            self.session.record_activity(CallActivityKind.PARTICIPANT_RELEASED,
                endpoint_id=self.endpoint_id, cause=TerminalReason.FORWARDED,
                destination=connected_party)

    async def retire(self, media: object, connected_party: str, *,
                     connection_retirement: asyncio.Future[None] | None = None) -> None:
        if not self.committed:
            raise RuntimeError("The membership has not committed")
        self.retirement.retire()
        if connection_retirement is not None:
            from ...core.task_cleanup import async_wait_for_cleanup
            await async_wait_for_cleanup(connection_retirement)
            return
        # Connection retirement owns captured consumers. The driver retirement
        # independently respects its signaling transaction's completion.
        if self.previous_connection is not None and self.previous_connection is not media:
            await self.previous_connection.stop()

    def withdraw(self) -> None:
        # Prepare did not remove a leg, replace a claim or revoke a descriptor.
        return
