# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Authoritative Call registry, participation indexes and supervised teardown."""

from __future__ import annotations
from ..call.causes import TerminalReason


import asyncio
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from .state import RuntimePhase
import logging
from typing import Any

from ..call.registry import CallRegistryOperations, committed_operation
from ..call.snapshots import CallStateSnapshot
from ..call.journal import CallCommitRecord
from ..call.facts import CallParticipants, CallRelations
from ..call.claims import EndpointClaimPhase, EndpointClaimReceipt
from ..call.origin import CallOrigin, CallPermissions
from ..call.session import CallToken, CleanupStage, CallSession, SessionHandoff, SessionTerminationResult
from ..call.termination import TerminationInitiator, TerminationIntent, TerminationObserver, TerminationPreparer
from ..call.phases import LegPhase, SessionPhase
from ...core.task_cleanup import async_wait_for_cleanup
from ...core.clock import Clock
from ..account.phone_endpoint import EndpointKind


_LOGGER = logging.getLogger(__name__)




class CallRegistry(CallRegistryOperations):
    """Own logical Calls, admitted operations and exact participant resources.

    Integration services and transport listeners have independent owners.
    Activation permits call admission without starting any external service.
    """


    def __init__(
        self,
        *,
        allow_dark_sessions: bool = False,
        clock: Clock | None = None,
    ) -> None:
        self.phase = RuntimePhase.DARK
        super().__init__(clock=clock)
        self.media_controller_lock = asyncio.Lock()
        self._generation = 0
        self._allow_dark_sessions = allow_dark_sessions
        self._state_depth = 0
        self._changed_sessions: dict[CallToken, CallSession] = {}
        self._state_publications: list[Callable[[], None]] = []
        self._state_listeners: set[Callable[[CallStateSnapshot], None]] = set()
        self._commit_listeners: dict[Callable[[CallCommitRecord], None], None] = {}
        self._commit_sequence = 0
        self._committed_records: deque[CallCommitRecord] = deque()
        self._publishing_records = False
        self.capture_view_facts: Callable[[CallSession], tuple[
            Iterable[tuple[str, tuple[str, ...]]], Iterable[tuple[str, object]],
        ]] | None = None
        self.capture_event_facts: Callable[[CallSession], Iterable[tuple[str, object]]] | None = None
        self.capture_projection_facts: Callable[[CallSession],
            Iterable[tuple[str, tuple[tuple[str, object], ...]]]] | None = None
        self._termination_preparer: TerminationPreparer | None = None
        self._termination_observer: TerminationObserver | None = None
        self._shutdown_task: asyncio.Task[None] | None = None
        self.refer_call: Any | None = None
        self.media_signaling_factory = None

    @property
    def active(self) -> bool:
        return self.phase is RuntimePhase.ACTIVE

    @contextmanager
    def state_operation(self) -> Iterator[None]:
        """Batch nested synchronous changes before exposing a complete result."""
        from ...core.transactions import MutationJournal, preserve
        publication_start = len(self._state_publications)
        previous_changed = dict(self._changed_sessions)
        with MutationJournal() as journal:
            self._state_depth += 1
            try:
                yield
            except BaseException:
                # Restore topology and facts before discarding only this
                # nested scope's pending adapter publications.
                try:
                    journal.rollback()
                finally:
                    del self._state_publications[publication_start:]
                    self._changed_sessions = previous_changed
                raise
            finally:
                self._state_depth -= 1
            if not self._state_depth:
                pending, self._changed_sessions = self._changed_sessions, {}
                publications, self._state_publications = self._state_publications, []
                # Reading a media owner can fail during publication. Prepare
                # every snapshot before advancing any event sequence or
                # committed projection or delivering adapter notifications.
                # A failed snapshot discards this local publication batch.
                try:
                    prepared = [(session, self._prepare_state(session))
                                for session in pending.values()]
                    for session, snapshot in prepared:
                        if snapshot is not None:
                            preserve(session, "committed_state")
                            preserve(session.event_context, "sequence", "state", "previous_state",
                                     "connected_at", "connected_at_epoch", "duration_seconds")
                    committed = [self._commit_prepared_state(session, snapshot)
                                 for session, snapshot in prepared if snapshot is not None]
                except BaseException:
                    self._state_depth += 1
                    try:
                        journal.rollback()
                    finally:
                        self._state_depth -= 1
                        self._changed_sessions = previous_changed
                        self._state_publications.clear()
                    raise
                # External observers cannot participate in, or roll back,
                # the completed mutation whose snapshot they are receiving.
                for snapshot in committed:
                    if snapshot is not None:
                        self._publish_state(snapshot)
                for publication in publications:
                    self.publish_after_state_commit(publication)
                journal.commit()

    def publish_after_state_commit(self, publication: Callable[[], None]) -> None:
        """Deliver a confirmed adapter fact after the enclosing state commit."""
        if self._state_depth:
            self._state_publications.append(publication)
            return
        from ...core.transactions import after_commit
        after_commit(publication)

    def subscribe_state(self, listener: Callable[[CallStateSnapshot], None]) -> Callable[[], None]:
        self._state_listeners.add(listener)
        return lambda: self._state_listeners.discard(listener)

    def subscribe_committed(self, listener: Callable[[CallCommitRecord], None]) -> Callable[[], None]:
        """Observe the one ordered record; subscribing creates no replay cache."""
        self._commit_listeners[listener] = None
        return lambda: self._commit_listeners.pop(listener, None)

    def _state_changed(self, session: CallSession) -> None:
        if self._state_depth:
            self._changed_sessions[session.token] = session
        else:
            self._commit_state(session)

    def _state_snapshot(self, session: CallSession) -> CallStateSnapshot:
        """Capture committed core facts plus the composed read-only view data."""
        media, presentation = (self.capture_view_facts(session)
                               if self.capture_view_facts is not None else ((), ()))
        return CallStateSnapshot.capture(session, media, presentation)

    def _prepare_state(self, session: CallSession) -> CallStateSnapshot | None:
        if session._state_notification_depth:
            session._state_notification_pending = True
            return None
        if self.sessions.get(session.call_id) is not session:
            return None
        if session.phase is SessionPhase.TERMINATING:
            return None
        snapshot = self._state_snapshot(session)
        previous = session.committed_state
        if snapshot == previous:
            return None
        return snapshot

    def _commit_prepared_state(self, session: CallSession,
                               snapshot: CallStateSnapshot) -> CallStateSnapshot:
        from ...core.transactions import preserve
        previous = session.committed_state
        context = session.event_context
        if context.state != session.state:
            self._advance_event_context(context, session.state)
        elif (previous is not None
                and snapshot.without_media_observations() != previous.without_media_observations()):
            context.sequence += 1
        event_facts = self.capture_event_facts(session) if self.capture_event_facts is not None else ()
        projection_facts = self.capture_projection_facts(session) if self.capture_projection_facts is not None else ()
        committed = replace(snapshot, sequence=context.sequence,
            event_facts=tuple(event_facts), projection_facts=tuple(projection_facts))
        session.committed_state = (replace(committed, new_activities=())
                                   if committed.new_activities else committed)
        preserve(session, "_pending_activities")
        session._pending_activities = ()
        return committed

    def _commit_state(self, session: CallSession, *, notify: bool = True) -> CallStateSnapshot | None:
        snapshot = self._prepare_state(session)
        if snapshot is None:
            return None
        committed = self._commit_prepared_state(session, snapshot)
        if notify:
            self._publish_state(committed)
        return committed

    def _publish_state(self, snapshot: CallStateSnapshot) -> None:
        from ...core.transactions import after_commit, current_journal, on_commit
        if current_journal() is None:
            # A supervised task can inherit a completed handoff's rollback
            # guard. Terminal records are immutable observations of that Call,
            # and must be delivered even though the old live guard is false.
            self._record_state(snapshot)
            self._drain_committed()
            return
        on_commit(lambda: self._record_state(snapshot))
        after_commit(self._drain_committed)

    def _record_state(self, snapshot: CallStateSnapshot) -> None:
        if snapshot.phase is SessionPhase.TERMINATED:
            retired = self.terminated_call_ids.get(snapshot.call_id)
            if retired is not None and retired[0] == snapshot.generation:
                context = retired[1]
                if context is not None:
                    # Queries retain the order of this exact committed record,
                    # without keeping the Call or a second snapshot history.
                    context.terminal_revision = snapshot.revision
        self._commit_sequence += 1
        self._committed_records.append(CallCommitRecord(self._commit_sequence, snapshot,
                                                        snapshot.new_activities))

    def _drain_committed(self) -> None:
        if self._publishing_records:
            return
        self._publishing_records = True
        try:
            while self._committed_records:
                record = self._committed_records.popleft()
                for listener in tuple(self._commit_listeners):
                    try:
                        listener(record)
                    except Exception:
                        _LOGGER.exception("Committed call observer failed")
                for state_listener in tuple(self._state_listeners):
                    try:
                        state_listener(record.snapshot)
                    except Exception:
                        _LOGGER.exception("Committed call observer failed")
        finally:
            self._publishing_records = False





    def bind_termination_preparer(self, preparer: TerminationPreparer) -> None:
        """Bind the synchronous adapter that captures terminal transport work."""

        if (
            self._termination_preparer is not None
            and self._termination_preparer is not preparer
        ):
            raise RuntimeError("PBX termination preparer is already bound")
        self._termination_preparer = preparer

    @property
    def has_termination_preparer(self) -> bool:
        return self._termination_preparer is not None

    def bind_termination_observer(self, observer: TerminationObserver) -> None:
        """Bind the single HA projection observer for terminal sessions."""

        if self._termination_observer is not None:
            raise RuntimeError("PBX termination observer is already bound")
        self._termination_observer = observer

    @property
    def has_termination_observer(self) -> bool:
        return self._termination_observer is not None

    def endpoint_claims_snapshot(self) -> dict[str, dict[str, str]]:
        """Return a detached compatibility projection of session claims."""

        return {
            call_id: dict(session.endpoint_claims)
            for call_id, session in self.calls.items()
            if session.endpoint_claims
        }

    def relays_snapshot(self) -> dict[str, Any]:
        """Return the live relay index derived from session-owned resources."""

        return self.resources_snapshot("relay")

    def resources_snapshot(self, prefix: str) -> dict[str, Any]:
        """Return one named class of resources from authoritative sessions."""
        return dict(self.resource_items(prefix)) if str(prefix or "").strip() else {}


    def client_watchers_snapshot(self) -> dict[str, asyncio.Task[Any]]:
        """Project each permanent driver's existing lifetime task."""
        return {leg.leg_id: task for session in self.calls.values()
                for leg in session.legs.values()
                if leg.driver is not None
                and (task := leg.driver.lifetime_task) is not None}

    def bridge_links_snapshot(self) -> dict[str, str]:
        """Return source-to-destination links stored by authoritative sessions."""
        return dict(self.bridge_link_items())

    def named_task_count(self, name: str) -> int:
        """Count unfinished tasks with one session-owned role."""

        return sum(
            1
            for session in self.calls.values()
            if (task := session.named_tasks.get(name)) is not None and not task.done()
        )

    @committed_operation
    def claim_endpoint(
        self,
        call_id: str,
        endpoint_id: str,
        *,
        role: str = "endpoint",
        adopt_transport: bool = False,
    ) -> bool:
        """Reserve one phone as a resource of the authoritative session."""

        registry = self._endpoint_registry
        session_id = self.resolve_session_id(str(call_id or "").strip())
        clean_endpoint_id = str(endpoint_id or "").strip()
        if registry is None or not clean_endpoint_id:
            return False
        if not session_id:
            raise ValueError("call_id must not be empty")
        session = self.sessions.get(session_id) or self.upsert(session_id, state="new")
        endpoint = registry.get(clean_endpoint_id) if hasattr(registry, "get") else None
        active_id = getattr(endpoint, "active_call_id", "")
        active = self.sessions.get(self.resolve_session_id(active_id)) if active_id else None
        answered_destination = False
        if active is not None and active.live:
            # Dial can receive a final answer before its common connection
            # publishes a bridge. The permanent participant already owns that
            # answer; a bridge projection must not hide it from consultation.
            answered_destination = any(
                leg.endpoint_id == clean_endpoint_id
                and leg.driver is not None
                and leg.driver.current()
                and leg.driver.answered
                for leg in active.legs.values()
            )
        consultation = (
            role == "source"
            and getattr(endpoint, "kind", None) in {EndpointKind.SIP_ACCOUNT, EndpointKind.ESPHOME}
            and active is not None
            and active.call_id != session.call_id
            and clean_endpoint_id in active.endpoint_claims
            # Native SIP peers may stage another source dialog for consultation
            # or REFER while their established conversation remains owned.
            # A confirmed callee also qualifies before the bridge commits.
            and (active.phase in {SessionPhase.ESTABLISHED, SessionPhase.HELD}
                 or answered_destination)
        )
        previous = session.endpoint_claims.get(clean_endpoint_id)
        retained_claim = any(isinstance(resource.value, EndpointClaimReceipt)
            and resource.value.endpoint_id == clean_endpoint_id and resource.value.retained
            for resource in session.resources)
        if (active_id == session.call_id and previous is None
                and not retained_claim and not adopt_transport):
            raise ValueError("An unowned endpoint claim cannot be adopted by a matching call ID")
        with SessionHandoff(self, session):
            self._own_endpoint_claim(session, clean_endpoint_id, role)
            if consultation:
                # Keep the established busy projection until it closes.
                pass
            elif adopt_transport and hasattr(registry, "adopt_transport_call"):
                self.adopt_event_observation(f"physical:{clean_endpoint_id}", session.call_id)
                registry.adopt_transport_call(clean_endpoint_id, session.call_id)
            else:
                registry.claim_call(clean_endpoint_id, session.call_id)
        return True

    def endpoint_claim_receipt(
        self, call_id: str, endpoint_id: str,
    ) -> EndpointClaimReceipt | None:
        """Capture the current admission without inferring it from a participant."""
        session = self.get_session(call_id)
        if session is None:
            return None
        name = f"endpoint_claim:{endpoint_id}"
        owner = next((resource.value for resource in session.resources
            if resource.name == name), None)
        return owner if isinstance(owner, EndpointClaimReceipt) and owner.current else None

    @committed_operation
    def retire_endpoint_claim(self, receipt: EndpointClaimReceipt) -> bool:
        """Withdraw control rights while retaining the exact busy reservation."""
        if not receipt.current:
            return False
        session = receipt.session
        resource = receipt.resource
        if resource is None:
            return False
        with SessionHandoff(self, session):
            session.release_resource(resource.name, value=receipt)
            session.endpoint_claims.pop(receipt.endpoint_id)
            receipt._set_phase(EndpointClaimPhase.RETIRED)
            session.add_resource(receipt.retired_resource_name, receipt,
                resource.closer, stage=CleanupStage.RESERVATION)
        return True

    def _own_endpoint_claim(
        self, session: CallSession, clean_endpoint_id: str, role: str,
    ) -> EndpointClaimReceipt:
        """Renew the single reservation owner even before its Leg is published."""
        registry = self._endpoint_registry
        previous = session.endpoint_claims.get(clean_endpoint_id)
        receipt = EndpointClaimReceipt(session, clean_endpoint_id, str(role or "endpoint"))
        predecessor = session.release_resource(receipt.resource_name)
        if predecessor is not None:
            predecessor.value._set_phase(EndpointClaimPhase.RELEASED)
        session.endpoint_claims[clean_endpoint_id] = receipt.role

        def release_claim(_reason: str) -> None:
            # Teardown may run after live authority was revoked. The retained
            # receipt, rather than the account/Call label, authorizes release.
            if not receipt.retained:
                return
            if receipt.phase is EndpointClaimPhase.ACTIVE:
                session.endpoint_claims.pop(clean_endpoint_id, None)
            receipt._set_phase(EndpointClaimPhase.RELEASED)
            if registry is not None and (not hasattr(registry, "get") or registry.get(clean_endpoint_id) is not None):
                self._release_endpoint_projection(clean_endpoint_id, session.call_id)

        session.add_resource(receipt.resource_name, receipt, release_claim,
            stage=CleanupStage.RESERVATION)
        for leg in session.legs.values():
            if (leg.projects_account and leg.endpoint_id == clean_endpoint_id
                    and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}):
                receipt.bind_projection(leg)
        if previous != session.endpoint_claims[clean_endpoint_id]:
            session.revision += 1
        return receipt

    def _release_endpoint_projection(self, endpoint_id: str, call_id: str) -> bool:
        """Keep a SIP phone busy while another owned dialog remains."""
        remaining = next((
            item.call_id for item in self.sessions.values()
            if item.phase is not SessionPhase.TERMINATED
            and any(isinstance(resource.value, EndpointClaimReceipt)
                and resource.value.endpoint_id == endpoint_id and resource.value.retained
                for resource in item.resources)
        ), "")
        if self._endpoint_registry is None:
            return False
        if remaining:
            return bool(self._endpoint_registry.release_call(
                endpoint_id, call_id, remaining_call_id=remaining,
            ))
        return bool(self._endpoint_registry.release_call(endpoint_id, call_id))

    def endpoint_claim_projection(self, endpoint_ids: Iterable[str]) -> dict[str, str]:
        """Read each affected phone's canonical selected call, including consultation."""
        if self._endpoint_registry is None:
            return {}
        return {endpoint_id: endpoint.active_call_id for endpoint_id in endpoint_ids
                if (endpoint := self._endpoint_registry.get(endpoint_id)) is not None}

    def restore_endpoint_claim_projection(self, claims: dict[str, str]) -> None:
        """Restore projections after a synchronous handoff restored its owners."""
        if self._endpoint_registry is None:
            return
        for endpoint_id, owner in claims.items():
            session = self.get_session(owner)
            if session is None or not session.live or endpoint_id not in session.endpoint_claims:
                raise RuntimeError("handoff claim owner changed")
            endpoint = self._endpoint_registry.get(endpoint_id)
            if endpoint is not None and endpoint.active_call_id != owner:
                if endpoint.active_call_id:
                    self._endpoint_registry.release_call(endpoint_id, endpoint.active_call_id, remaining_call_id=owner)
                else:
                    self._endpoint_registry.claim_call(endpoint_id, owner)

    @committed_operation
    def transfer_endpoint_claim(
        self, source_id: str, destination_id: str, endpoint_id: str, *,
        receipt: EndpointClaimReceipt | None = None,
    ) -> None:
        """Move a live claim without briefly publishing the phone as idle."""
        source, destination = self.get_session(source_id), self.get_session(destination_id)
        if source is None or destination is None or source is destination:
            raise ValueError("claim transfer requires two distinct sessions")
        source.ensure_live()
        destination.ensure_live()
        if self._endpoint_registry is None:
            raise RuntimeError("The Call has no endpoint directory")
        endpoint = self._endpoint_registry.require(endpoint_id)
        current = self.endpoint_claim_receipt(source_id, endpoint_id)
        if (endpoint.active_call_id != source_id or current is None
                or receipt is not None and current is not receipt):
            raise ValueError("source no longer owns the phone claim")
        if endpoint_id in destination.endpoint_claims:
            raise ValueError("destination already owns the phone claim")
        role = source.endpoint_claims.pop(endpoint_id)
        source.release_resource(current.resource_name, value=current)
        current._set_phase(EndpointClaimPhase.RELEASED)
        self._own_endpoint_claim(destination, endpoint_id, role)
        self._endpoint_registry.release_call(endpoint_id, source_id, remaining_call_id=destination_id)
        source.revision += 1
        source.state_changed()
        destination.state_changed()

    @committed_operation
    def release_endpoint_claim(
        self,
        call_id: str,
        endpoint_id: str,
        *,
        retain_participant: bool = False,
        receipt: EndpointClaimReceipt | None = None,
    ) -> bool:
        """Release one losing phone without terminating the whole call."""

        session_id = self.resolve_session_id(str(call_id or "").strip())
        session = self.sessions.get(session_id)
        clean_endpoint_id = str(endpoint_id or "").strip()
        if (
            session is None
            or not session.live
        ):
            return False
        if receipt is not None and (
            receipt.session is not session or receipt.endpoint_id != clean_endpoint_id
            or not receipt.retained
        ):
            return False
        current_receipt = receipt or self.endpoint_claim_receipt(session.call_id, clean_endpoint_id)
        if current_receipt is None:
            return False
        resource = current_receipt.resource
        if resource is None:
            return False
        registry = self._endpoint_registry
        was_active = current_receipt.phase is EndpointClaimPhase.ACTIVE
        if was_active:
            session.endpoint_claims.pop(clean_endpoint_id, None)
        current_receipt._set_phase(EndpointClaimPhase.RELEASED)
        session.release_resource(
            resource.name,
            value=current_receipt,
        )
        participant = current_receipt.projected_participant
        if (was_active and not retain_participant and participant is not None
                and session.legs.get(participant.leg_id) is participant
                and participant.endpoint_id == clean_endpoint_id
                and participant.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}):
            self.observe_leg(session.call_id, participant, role=participant.role,
                             endpoint_id=clean_endpoint_id, state="cancelled",
                             generation=session.generation)
        released = False
        if registry is not None and (
            not hasattr(registry, "get") or registry.get(clean_endpoint_id) is not None
        ):
            released = self._release_endpoint_projection(clean_endpoint_id, session.call_id)
        if released:
            session.revision += 1
        session.state_changed()
        return released

    def release_endpoint_claims(self, call_id: str) -> None:
        """Release every phone claim owned by one live call."""

        session_id = self.resolve_session_id(str(call_id or "").strip())
        session = self.sessions.get(session_id)
        if session is None:
            return
        for endpoint_id in tuple(session.endpoint_claims):
            self.release_endpoint_claim(session.call_id, endpoint_id)

    def activate(self) -> None:
        """Make this owner authoritative without starting any I/O itself."""

        if self.phase is not RuntimePhase.DARK:
            raise RuntimeError(f"cannot activate PBX runtime from {self.phase.value}")
        self.phase = RuntimePhase.ACTIVE

    def _on_terminated(
        self,
        session: CallSession,
        _result: SessionTerminationResult,
    ) -> None:
        if self.calls.get(session.call_id) is not session:
            return
        for related in tuple(self.calls.values()):
            if (related is not session and related.live
                    and related.relations.source_call_id == session.call_id):
                # Preserve policy subjects added during the source's life,
                # before its live ancestry link leaves the registry.
                related.inherit_routing(session)
        self._retire_observation(session)
        self.calls.pop(session.call_id, None)
        self._publish_terminal_state(session)

    def _publish_terminal_state(self, session: CallSession) -> None:
        session.committed_state = CallStateSnapshot.capture(session)
        self._publish_state(session.committed_state)

    def create_session(
        self,
        call_id: str,
        *,
        phase: SessionPhase = SessionPhase.NEW,
        event_only: bool = False,
        routing_origin: CallOrigin | None = None,
        routing_permissions: CallPermissions | None = None,
        participants: CallParticipants | None = None,
        relations: CallRelations | None = None,
        **metadata: Any,
    ) -> CallSession:
        """Create one unique live generation and publish its initial state."""

        if self.phase is not RuntimePhase.ACTIVE and not (
            self.phase is RuntimePhase.DARK and self._allow_dark_sessions
        ):
            raise RuntimeError("PBX runtime is not active")
        clean_call_id = str(call_id or "").strip()
        if not clean_call_id:
            raise ValueError("call_id must not be empty")
        current = self.calls.get(clean_call_id)
        if current is not None:
            raise ValueError(f"call_id {clean_call_id!r} is already active")
        self._generation += 1
        session = CallSession(
            clean_call_id,
            self._generation,
            phase=phase,
            observation_only=event_only,
            termination_preparer=self._termination_preparer,
            termination_observer=self._termination_observer,
            on_terminated=self._on_terminated,
            state_runtime=self,
        )
        session.set_routing(origin=routing_origin, permissions=routing_permissions)
        if participants is not None:
            if not isinstance(participants, CallParticipants):
                raise TypeError("Call participants require CallParticipants")
            session._participants = participants
        if relations is not None:
            if not isinstance(relations, CallRelations):
                raise TypeError("Call relationships require CallRelations")
            session._relations = relations
        session.update_metadata(**metadata)
        source_id = session.relations.source_call_id
        source = self.get_session(self.resolve_session_id(source_id)) if source_id else None
        if source is not None:
            # A related call can outlive its originating membership. Keep its
            # authorization subjects before that source leaves the registry.
            session.inherit_routing(source)
        self.calls[clean_call_id] = session
        session._state_observer = self._state_changed
        return session

    def _reusable_session(self, call_id: str) -> CallSession | None:
        session = self.get_session(call_id)
        if session is not None and not session.live and self.phase is RuntimePhase.DARK:
            self._retire_observation(session)
            self.calls.pop(session.call_id, None)
            session = None
        return session

    def observe_session(self, call_id: str) -> CallSession:
        """Attach an observation to the existing call or open an observation-only generation."""
        session = self._reusable_session(call_id)
        if session is not None:
            return session
        return self.create_session(call_id, event_only=True)

    def ensure_session(
        self,
        call_id: str,
        *,
        routing_origin: CallOrigin | None = None,
        routing_permissions: CallPermissions | None = None,
        participants: CallParticipants | None = None,
        relations: CallRelations | None = None,
        **metadata: Any,
    ) -> CallSession:
        """Return the live authoritative generation, creating it if needed."""

        session = self._reusable_session(call_id)
        if session is None:
            return self.create_session(call_id, event_only=False, routing_origin=routing_origin,
                routing_permissions=routing_permissions, participants=participants,
                relations=relations, **metadata)
        session.set_routing(origin=routing_origin, permissions=routing_permissions)
        if participants is not None:
            if not isinstance(participants, CallParticipants):
                raise TypeError("Call participants require CallParticipants")
            session._participants = participants
        if relations is not None:
            if not isinstance(relations, CallRelations):
                raise TypeError("Call relationships require CallRelations")
            session._relations = relations
        if metadata:
            session.update_metadata(**metadata)
        return session

    async def _run_shutdown(self) -> None:
        self.phase = RuntimePhase.STOPPING
        sessions = tuple(self.calls.values())
        if sessions:
            await asyncio.gather(
                *(
                    session.terminate(
                        TerminationIntent(
                            TerminalReason.RUNTIME_SHUTDOWN,
                            initiator=TerminationInitiator.RUNTIME,
                        )
                    )
                    for session in sessions
                ),
                return_exceptions=True,
            )
        self.phase = RuntimePhase.STOPPED

    async def shutdown(self) -> None:
        """Drain all Calls; repeated or cancelled waiters retain one barrier."""

        if self._shutdown_task is None:
            self._shutdown_task = asyncio.create_task(
                self._run_shutdown(),
                name="voip-pbx-runtime-shutdown",
            )
        await async_wait_for_cleanup(self._shutdown_task)
