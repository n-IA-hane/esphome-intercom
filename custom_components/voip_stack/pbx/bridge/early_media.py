# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""One provisional media selection on a pending Dial operation.

An early attachment owns no answer and adopts no winner. The final topology
transaction may replace it without changing either participant's ports.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from ...core.transactions import preserve
from ..call.session import CallSession, CleanupStage, SessionHandoff
from .connection import ConnectionPreparationAuthority


if TYPE_CHECKING:
    from ..call.connection_ports import ConversationRelay, PreparedConnectionBackend
    from ..call.leg_driver import LegDriver
    from ..call.operations import CallOperation


def selected_early_media(session: CallSession) -> EarlyMediaSelection | None:
    registry = session.state_runtime
    if registry is None:
        return None
    resource: object = registry.resource_for(session.call_id, "early_media")
    if resource is not None and not isinstance(resource, EarlyMediaSelection):
        raise RuntimeError("The provisional media resource belongs to another owner")
    return resource


class EarlyMediaSelection:
    """An exact provisional consumer, never a lookup of a successor to stop."""

    def __init__(self, session: CallSession, source_driver: LegDriver, destination_driver: LegDriver,
                 backend: PreparedConnectionBackend, operation: CallOperation) -> None:
        self.session = session
        self.source_driver, self.destination_driver = source_driver, destination_driver
        self.backend, self.relay, self.operation = backend, backend.relay, operation
        self.control = session.control
        self._close_task: asyncio.Task[None] | None = None
        self.adopted = False
        self.received_audio = False

    def validate(self) -> None:
        self.operation.require_current()
        self.source_driver.require_current()
        self.destination_driver.require_current()
        registry = self.session.state_runtime
        if (registry is None or self.session.control is not self.control
                or selected_early_media(self.session) is not self
                or registry.resource_for(self.session.call_id, "relay") is not self.relay
                or self.session.answer_committed or self._close_task is not None or self.adopted
                or not all(item.attachment.current for item in self.relay.prepared_attachments[:2])):
            raise RuntimeError("The provisional media selection was superseded")

    def promote(self) -> None:
        """Transfer this same consumer to the final conversation transaction."""
        self.validate()
        preserve(self, "adopted")
        self.session.release_resource(f"early_media:{self.session.call_id}", value=self)
        self.adopted = True

    async def close(self, _reason: str = "") -> None:
        if self.adopted:
            return
        if self._close_task is None:
            session, relay = self.session, self.relay
            registry = session.state_runtime
            # Teardown may already have detached the complete resource set.
            # While live, detach only this selection before the first await.
            if registry is not None and session.live and registry.get_session(session.call_id) is session:
                with SessionHandoff(registry, session):
                    session.release_resource(f"early_media:{session.call_id}", value=self)
                    if registry.resource_for(session.call_id, "relay") is relay:
                        session.release_resource(f"relay:{session.call_id}", value=relay)
                        self.destination_driver.leg.observe_early_media("")
                        session.state_changed()
            self._close_task = session.create_cleanup_task(relay.stop(),
                name=f"early-media-retire:{id(self):x}")
        await asyncio.shield(self._close_task)


class PreparedEarlyMedia:
    def __init__(self, selection: EarlyMediaSelection, authority: ConnectionPreparationAuthority) -> None:
        self.selection, self.authority = selection, authority
        self.committed = False

    def validate(self) -> None:
        value = self.selection
        value.operation.require_current()
        self.authority.validate()
        if self.committed or value.session.answer_committed or selected_early_media(value.session) is not None:
            raise RuntimeError("Another offer owns provisional media")
        value.backend.validate()

    def commit(self) -> EarlyMediaSelection:
        value, session = self.selection, self.selection.session
        registry = session.state_runtime
        if registry is None:
            raise RuntimeError("The provisional media Call has no operational runtime")

        def publish() -> None:
            self.validate()
            preserve(self, "committed")

            def commit_owner(connection: ConversationRelay) -> None:
                registry.attach_relay(session.call_id, connection)
                session.add_resource(f"early_media:{session.call_id}", value,
                    value.close, stage=CleanupStage.MEDIA)
                self.committed = True

            value.backend.commit(commit_owner=commit_owner,
                ownership_sessions=self.authority.owners)
        value.operation.commit(publish)
        return value

    async def rollback(self) -> None:
        if self.committed:
            await self.selection.close()
        else:
            await self.selection.backend.rollback()


async def prepare_early_media(session: CallSession, source_driver: LegDriver, destination_driver: LegDriver,
                             destination: object, *, operation: CallOperation) -> PreparedEarlyMedia | None:
    """Prepare audio using the same media backend as the final conversation."""
    operation.require_current()
    authority = ConnectionPreparationAuthority.capture(session, source_driver, destination_driver)
    if session.answer_committed or selected_early_media(session) is not None:
        return None
    # An established conversation is kept through forward/transfer ringing.
    if any(connection is not None for _, connection in authority.connections):
        return None
    source = await source_driver.acquire_source()
    authority.validate()
    operation.require_current()
    registry = session.state_runtime
    factory = registry.connection_factory if registry is not None else None
    if factory is None:
        raise RuntimeError("The PBX has no composed media backend")
    backend = await factory(session, source_driver, destination_driver,
        source, destination, provisional=True)
    prepared = PreparedEarlyMedia(EarlyMediaSelection(session,
        source_driver, destination_driver, backend, operation), authority)
    try:
        # The backend has prepared both permanent ports. A provisional SDP must
        # return to the SIP exchange even while a document's audio is unopened.
        prepared.validate()
        return prepared
    except BaseException:
        await prepared.rollback()
        raise
