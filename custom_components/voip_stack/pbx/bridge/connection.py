# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Atomic conversation membership over permanent participant ports.

Dial, pickup and transfer supply admitted drivers. This owner publishes one
connection and one set of participants; transport composition supplies only
the prepared media backend. Network waits never run inside the mutation.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Self, TYPE_CHECKING

from ...core.transactions import preserve
from ..call.session import CallLeg, CallSession, CleanupStage, SessionHandoff, SessionTerminationResult
from ..call.connection_ports import ConversationRelay, CurrentAttachment, PreparedConnectionBackend, RetirableConnection
from ..call.termination import TerminationIntent
from ..call.observations import CallState, conversation_owner_label
from ..call.causes import TerminalReason

if TYPE_CHECKING:
    from ..call.control import CallControl
    from ..call.leg_driver import LegDriver
    from .early_media import EarlyMediaSelection
    from ..call.registry import CallRegistryOperations
    from .membership import MembershipChange


type Retirement = Callable[[], Awaitable[None]]


def _registry(session: CallSession) -> CallRegistryOperations:
    if session.state_runtime is None:
        raise RuntimeError("The conversation no longer has a call registry")
    return session.state_runtime


_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ConnectionPreparationAuthority:
    """Membership and media ownership captured before the first I/O wait."""

    session: CallSession
    drivers: tuple[LegDriver, LegDriver]
    participants: tuple[CallLeg, CallLeg]
    owners: tuple[CallSession, CallSession]
    controls: tuple[tuple[CallSession, CallControl], ...]
    connections: tuple[tuple[CallSession, RetirableConnection | None], ...]

    @classmethod
    def capture(cls, session: CallSession, source_driver: LegDriver, destination_driver: LegDriver) -> Self:
        drivers = (source_driver, destination_driver)
        owners = (source_driver.session, destination_driver.session)
        sessions = tuple(dict.fromkeys((session, *owners)))
        registry = _registry(session)
        value = cls(session, drivers, (source_driver.leg, destination_driver.leg), owners,
            tuple((owner, owner.control) for owner in sessions),
            tuple((owner, registry.resource_for(owner.call_id, "relay")) for owner in sessions))
        value.validate()
        return value

    def validate(self) -> None:
        registry = _registry(self.session)
        for owner, control in self.controls:
            control.require_current()
            if owner.control is not control or registry.get_session(owner.call_id) is not owner:
                raise RuntimeError("The prepared conversation changed authority")
        for driver, owner, leg in zip(self.drivers, self.owners, self.participants, strict=True):
            driver.require_current()
            if driver.session is not owner or owner.legs.get(leg.leg_id) is not leg:
                raise RuntimeError("A prepared participant changed membership")
        for owner, connection in self.connections:
            if registry.resource_for(owner.call_id, "relay") is not connection:
                raise RuntimeError("The preceding conversation changed during preparation")


@dataclass(frozen=True, slots=True)
class ConnectionCommitReceipt:
    session: CallSession
    control: CallControl
    connection: ConversationRelay
    participants: tuple[CallLeg, CallLeg]
    attachments: tuple[CurrentAttachment, ...]
    drivers: tuple[LegDriver, LegDriver]

    @property
    def source_driver(self) -> LegDriver:
        return self.drivers[0]

    @property
    def destination_driver(self) -> LegDriver:
        return self.drivers[1]

    @property
    def current(self) -> bool:
        session, registry = self.session, self.session.state_runtime
        return bool(session.live and not session.absorbed_into_call_id
            and registry is not None and registry.get_session(session.call_id) is session
            and session.control is self.control
            and registry.resource_for(session.call_id, "relay") is self.connection
            and all(session.legs.get(leg.leg_id) is leg and leg.driver is driver
                    for leg, driver in zip(self.participants, self.drivers, strict=True))
            and all(attachment.current for attachment in self.attachments))

    def require_current(self) -> None:
        if not self.current:
            raise RuntimeError("The committed conversation was superseded")

    def terminate_if_current(self, intent: TerminationIntent) -> asyncio.Task[SessionTerminationResult] | None:
        if self.current:
            return self.session.start_termination(intent)
        return None


def publish_conversation(
    session: CallSession, source_driver: LegDriver, destination_driver: LegDriver, connection: ConversationRelay, *,
    route_kind: str = "bridge", connected_party: str = "", forwarded: bool = False,
) -> ConversationRelay:
    """Publish the core facts once, without interpreting a transport kind."""
    registry = _registry(session)
    for driver in (source_driver, destination_driver):
        if driver is None or driver.leg.driver is not driver:
            raise RuntimeError("A conversation requires permanent participant drivers")
        driver.require_current()
    if source_driver.session is not session or destination_driver.session is not session:
        raise RuntimeError("Conversation participants must belong to the receiving call")
    source, destination = source_driver.leg, destination_driver.leg
    if source is destination:
        raise ValueError("A conversation requires two distinct participants")
    for leg, role in ((source, "source"), (destination, "destination")):
        if leg.endpoint_id and session.endpoint_claims.get(leg.endpoint_id) != role:
            if not registry.claim_endpoint(session.call_id, leg.endpoint_id, role=role):
                raise RuntimeError("The participant's account is no longer admitted")
    current = registry.resource_for(session.call_id, "relay")
    if current is not None and current is not connection:
        registry.release_resource(session.call_id, f"relay:{session.call_id}", value=current)
    registry.attach_relay(session.call_id, connection)
    source.role, destination.role = "caller", "callee"
    registry.leg_index[source.leg_id] = session.call_id
    registry.observe_leg(session.call_id, destination, role="callee",
        endpoint_id=destination.endpoint_id, state=CallState.IN_CALL,
        generation=session.generation)
    session.update_participants(source_endpoint_id=source.endpoint_id,
        endpoint_id=source.endpoint_id, dest_endpoint_id=destination.endpoint_id,
        target_endpoint_id=destination.endpoint_id, ring_endpoint_ids=())
    session.relate_calls(bridge_dest_call_id=destination.leg_id)
    session.callee = connected_party or session.callee
    session.route_kind = route_kind
    label = conversation_owner_label(source.kind, destination.kind, forwarded=forwarded)
    session.install_conversation_control(label)
    session.materialize()
    session.state_changed()
    return connection


class PreparedParticipantConnection:
    """A topology preparation whose late work holds an exact commit receipt."""

    def __init__(
        self, session: CallSession, source_driver: LegDriver, destination_driver: LegDriver,
        backend: PreparedConnectionBackend, *, authority: ConnectionPreparationAuthority,
        membership_change: MembershipChange | None = None, early_selection: EarlyMediaSelection | None = None,
    ) -> None:
        self.session, self.registry = session, _registry(session)
        self.source_driver, self.destination_driver = source_driver, destination_driver
        self.backend, self.relay = backend, backend.relay
        self.membership_change = membership_change
        self.early_selection = early_selection
        self.authority = authority
        self.control = authority.controls[0][1]
        self.participants = authority.participants
        self.owners = authority.owners
        self.previous_connections = tuple((owner, value) for owner, value in authority.connections
            if value is not None)
        self.committed = False
        self.receipt: ConnectionCommitReceipt | None = None
        self._completion: asyncio.Task[ConversationRelay] | None = None
        self._retirement: asyncio.Task[None] | None = None
        self._video_acceptance: asyncio.Future[bool] | None = None
        self._retire_callback: Retirement | None = None
        self._retirement_name = f"retired_connections:{id(self):x}"

    def validate(self) -> None:
        if self.committed or self.session.control is not self.control:
            raise RuntimeError("The conversation preparation lost its authority")
        self.authority.validate()
        if self.membership_change is not None:
            self.membership_change.validate()
        if self.early_selection is not None:
            self.early_selection.validate()
        else:
            self.backend.validate()

    def commit(
        self, *, publish: Callable[[ConversationRelay], None] | None = None,
        ownership_sessions: tuple[CallSession, ...] = (), route_kind: str = "bridge", connected_party: str = "",
        move_participants: Callable[[SessionHandoff], None] | None = None, retire: Retirement | None = None,
        forwarded: bool = False,
    ) -> ConversationRelay:
        self.validate()
        owners = tuple(dict.fromkeys((*self.owners, *ownership_sessions)))
        with SessionHandoff(self.registry, self.session, *owners) as handoff:
            preserve(self, "committed", "receipt", "_retire_callback")
            self._retire_callback = retire
            if self.membership_change is not None:
                self.membership_change.preserve(handoff)

            def commit_owner(connection: ConversationRelay) -> None:
                retained_media = tuple(receipt for driver in (self.source_driver, self.destination_driver)
                    if (receipt := driver.leg.accepted_media_receipt) is not None and receipt.current)
                if self.membership_change is not None:
                    self.membership_change.publish(connection)
                if move_participants is not None:
                    move_participants(handoff)
                publish_conversation(self.session, self.source_driver,
                    self.destination_driver, connection,
                    route_kind=route_kind, connected_party=connected_party, forwarded=forwarded)
                for receipt in retained_media:
                    receipt.retain_after_connection(self.session)
                audio = tuple(item.attachment for item in connection.prepared_attachments[:2])
                self.receipt = ConnectionCommitReceipt(self.session, self.session.control,
                    connection, self.participants, audio, self.authority.drivers)
                self.committed = True
                # The receiving call takes exact teardown ownership in this
                # transaction. C2 termination must not race a second stop of
                # the same predecessor after its participant has moved.
                for owner, previous in self.previous_connections:
                    if previous is not connection and self.registry.resource_for(owner.call_id, "relay") is previous:
                        self.registry.release_resource(owner.call_id, f"relay:{owner.call_id}", value=previous)
                self.session.add_resource(self._retirement_name, self,
                    self._close_previous, stage=CleanupStage.MEDIA)
                if publish is not None:
                    publish(connection)

            if self.early_selection is not None:
                self.early_selection.promote()
                commit_owner(self.relay)
            else:
                self.backend.commit(commit_owner=commit_owner,
                    ownership_sessions=owners)
            optional = self.registry.optional_connection_video
            if optional is not None and self.relay.video_upgrade.task is None:
                # The document can already be in_call at this publication.
                # Capture its optional task now; only start video after answer.
                receipt = self.receipt
                if receipt is None:
                    raise RuntimeError("The backend did not publish its prepared conversation")
                accepted: asyncio.Future[bool] = asyncio.get_running_loop().create_future()

                async def prepare_optional() -> object:
                    if await accepted and receipt.current:
                        return await optional(self.session, self.source_driver,
                            self.destination_driver, self.relay, receipt)
                    return None

                handoff.preserve(self, "_video_acceptance")
                self._video_acceptance = accepted
                upgrade = self.relay.video_upgrade.start(self.session, prepare_optional())
                # Cancellation may precede even the first coroutine step.
                # The same optional task settles its otherwise unused gate.
                upgrade.add_done_callback(lambda _task: accepted.cancel())
        return self.relay

    async def retire_previous(self, *, retire: Retirement | None = None) -> None:
        if not self.committed:
            raise RuntimeError("The conversation has not committed")
        if retire is not None:
            if self._retire_callback is not None and self._retire_callback != retire:
                raise RuntimeError("The predecessor cleanup owner already exists")
            self._retire_callback = retire
        if self._retirement is None:
            async def drain() -> None:
                if self.membership_change is not None:
                    self.membership_change.retirement.retire()
                failures = []
                drained: set[int] = set()
                for owner, connection in self.previous_connections:
                    if connection is self.relay or id(connection) in drained:
                        continue
                    drained.add(id(connection))
                    try:
                        await connection.stop()
                    except BaseException as error:
                        failures.append(error)
                if self._retire_callback is not None:
                    try:
                        await self._retire_callback()
                    except BaseException as error:
                        failures.append(error)
                if self.session.live:
                    self.session.release_resource(self._retirement_name, value=self)
                if failures:
                    raise BaseExceptionGroup("Retired conversation cleanup failed", failures)
            self._retirement = self.session.create_cleanup_task(drain(),
                name=f"connection-retire:{id(self):x}")
        from ...core.task_cleanup import async_wait_for_owned_task
        await async_wait_for_owned_task(self._retirement)

    async def _close_previous(self, _reason: str = "") -> None:
        await self.retire_previous()

    async def complete(self, *, on_connected: Callable[[ConnectionCommitReceipt], None] | None = None,
                       retire: Retirement | None = None) -> ConversationRelay:
        """Accepted connection work outlives cancellation of its command."""
        if not self.committed:
            raise RuntimeError("The conversation has not committed")
        if self._completion is None:
            async def finish() -> ConversationRelay:
                receipt = self.receipt
                if receipt is None:
                    raise RuntimeError("The prepared conversation has no commit receipt")
                accepted = self._video_acceptance
                try:
                    receipt.require_current()
                    await self.source_driver.answer(connected_party=self.session.callee,
                        route_kind=self.session.route_kind, media=self.backend, owner=self.session.owner)
                    receipt.require_current()
                    for driver in (self.source_driver, self.destination_driver):
                        driver.activate_membership()
                    if on_connected is not None:
                        on_connected(receipt)
                except BaseException:
                    if accepted is not None and not accepted.done():
                        accepted.set_result(False)
                    receipt.terminate_if_current(TerminationIntent(
                        TerminalReason.MEDIA_ERROR, detail="conversation_connection_failed"))
                    raise
                if accepted is not None and not accepted.done():
                    accepted.set_result(True)
                try:
                    await self.retire_previous(retire=retire)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # The superseded consumer's failed teardown does not revoke
                    # the current conversation or acquire its media resources.
                    _LOGGER.exception("Retired connection cleanup failed call_id=%s", self.session.call_id)
                return self.relay
            self._completion = self.session.create_task(finish(),
                name=f"connection-complete:{id(self):x}")
        from ...core.task_cleanup import async_wait_for_owned_task
        return await async_wait_for_owned_task(self._completion)

    async def rollback(self) -> None:
        if not self.committed and self.early_selection is None:
            await self.backend.rollback()


async def prepare_participant_connection(
    session: CallSession, source_driver: LegDriver, destination_driver: LegDriver, *,
    membership_change: MembershipChange | None = None,
) -> PreparedParticipantConnection:
    """Use exactly the two already admitted legs; preparation creates no call."""
    for driver in (source_driver, destination_driver):
        if driver is None or driver.leg.driver is not driver:
            raise RuntimeError("A conversation requires permanent participant drivers")
        driver.require_current()
    if source_driver.registry is not session.state_runtime or destination_driver.registry is not session.state_runtime:
        raise ValueError("Participants must belong to one PBX runtime")
    if source_driver.leg is destination_driver.leg:
        raise ValueError("A participant cannot be connected to itself")
    authority = ConnectionPreparationAuthority.capture(session, source_driver, destination_driver)
    from .early_media import selected_early_media
    early_selection = selected_early_media(session)
    if early_selection is not None and (early_selection.source_driver is not source_driver
            or early_selection.destination_driver is not destination_driver):
        early_selection = None
    left = await source_driver.acquire_source()
    authority.validate()
    right = await destination_driver.acquire_source()
    authority.validate()
    if membership_change is not None:
        membership_change.validate()
    factory = _registry(session).connection_factory
    if factory is None:
        raise RuntimeError("The PBX has no composed media backend")
    backend = (early_selection.backend if early_selection is not None else
        await factory(session, source_driver, destination_driver, left, right))
    prepared = PreparedParticipantConnection(session, source_driver,
        destination_driver, backend, authority=authority, membership_change=membership_change,
        early_selection=early_selection)
    try:
        prepared.validate()
        await source_driver.prepare_answer()
        prepared.validate()
        return prepared
    except BaseException:
        await prepared.rollback()
        raise
