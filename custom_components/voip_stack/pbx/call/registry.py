# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Authoritative Call mutations, grants and exact participation retirement."""

from __future__ import annotations



from .observations import CallState, TERMINAL_STATES, observation_cause
from .causes import TerminalReason
from .facts import CallDocumentControllerBinding, CallDocumentControllerGrant, CallParticipants, CallRelations, PROTECTED_CALL_KEYS
from .origin import CallOrigin, CallPermissions

import asyncio
from abc import ABC, abstractmethod
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Collection, Iterable
from contextlib import AbstractContextManager
import logging
import time
from dataclasses import replace
from functools import wraps
from typing import Any, Concatenate, Iterator, Literal, ParamSpec, Protocol, TypeVar

from .claims import EndpointClaimReceipt
from .connection_ports import ConnectionFactory, OptionalConnectionVideo
from ...core.clock import Clock, EventLoopClock
from .media import MediaIdentity, MediaLeg, MediaStreamOwner
from .leg_driver import LegDriver
from .control import CallControl
from .route_selection import DestinationSelection
from .phases import LegKind, LegPhase, SessionPhase
from .session import CallArtifacts, CallEventContext, CallLeg, CleanupStage, CallSession, SessionTerminationResult, ManagedResource, _Unchanged, _UNCHANGED
from .termination import TerminationIntent, TerminationPreparation
from ...core.utilities.media_reservation import release_media_reservation
from ...core.task_cleanup import async_wait_for_cleanup

_LOGGER = logging.getLogger(__name__)

LegRole = Literal[
    "callback",
    "caller",
    "callee",
    "trunk",
    'browser_phone',
    "esp",
    "softphone",
    "router",
    "assist",
    "local_phone",
]
CallOwner = Literal[
    "", 'browser_phone', "router", "bridge", "assist", "local_bridge", "terminal"
]


MAX_TERMINATED_CALL_IDS = 512


class CommittedCallOwner(Protocol):
    """The mutation journal provided by the concrete authoritative registry."""

    def state_operation(self) -> AbstractContextManager[None]: ...


_Owner = TypeVar("_Owner", bound=CommittedCallOwner)
_Parameters = ParamSpec("_Parameters")
_Result = TypeVar("_Result")


def committed_operation(
    method: Callable[Concatenate[_Owner, _Parameters], _Result],
) -> Callable[Concatenate[_Owner, _Parameters], _Result]:
    """Expose nested synchronous registry updates as one completed operation."""
    @wraps(method)
    def apply(
        self: _Owner, /, *args: _Parameters.args, **kwargs: _Parameters.kwargs
    ) -> _Result:
        with self.state_operation():
            return method(self, *args, **kwargs)
    return apply


_PUBLIC_PHASES: dict[str, SessionPhase] = {
    "new": SessionPhase.NEW,
    "routing": SessionPhase.ROUTING,
    "route_requested": SessionPhase.ROUTING,
    "calling": SessionPhase.CALLING,
    "remote_ringing": SessionPhase.RINGING,
    "ringing": SessionPhase.RINGING,
    "connecting": SessionPhase.CONNECTING,
    "answered": SessionPhase.ESTABLISHED,
    "in_call": SessionPhase.ESTABLISHED,
    "established": SessionPhase.ESTABLISHED,
    "held": SessionPhase.HELD,
    "transferring": SessionPhase.TRANSFERRING,
}

_OBSERVED_PHASE_TRANSITIONS: dict[SessionPhase, frozenset[SessionPhase]] = {
    SessionPhase.NEW: frozenset(
        {
            SessionPhase.ROUTING,
            SessionPhase.CALLING,
            SessionPhase.RINGING,
            SessionPhase.CONNECTING,
            SessionPhase.ESTABLISHED,
        }
    ),
    SessionPhase.ROUTING: frozenset(
        {
            SessionPhase.CALLING,
            SessionPhase.RINGING,
            SessionPhase.CONNECTING,
            SessionPhase.ESTABLISHED,
        }
    ),
    SessionPhase.CALLING: frozenset(
        {
            SessionPhase.RINGING,
            SessionPhase.CONNECTING,
            SessionPhase.ESTABLISHED,
        }
    ),
    SessionPhase.RINGING: frozenset(
        {SessionPhase.CONNECTING, SessionPhase.ESTABLISHED}
    ),
    # A failed forward may deliberately resume the original ringing endpoint.
    SessionPhase.CONNECTING: frozenset(
        {SessionPhase.RINGING, SessionPhase.ESTABLISHED}
    ),
    SessionPhase.ESTABLISHED: frozenset({SessionPhase.HELD, SessionPhase.TRANSFERRING}),
    SessionPhase.HELD: frozenset({SessionPhase.ESTABLISHED, SessionPhase.TRANSFERRING}),
    SessionPhase.TRANSFERRING: frozenset({SessionPhase.ESTABLISHED}),
}

_PUBLIC_LEG_PHASES: dict[str, LegPhase] = {
    "new": LegPhase.NEW,
    "routing": LegPhase.NEW,
    "route_requested": LegPhase.NEW,
    "calling": LegPhase.INVITING,
    "connecting": LegPhase.INVITING,
    "remote_ringing": LegPhase.RINGING,
    "ringing": LegPhase.RINGING,
    "answered": LegPhase.ANSWERED,
    "in_call": LegPhase.ANSWERED,
    "established": LegPhase.ANSWERED,
    "transferring": LegPhase.ANSWERED,
    "held": LegPhase.HELD,
    "terminating": LegPhase.CLOSING,
    "terminated": LegPhase.CLOSED,
    "idle": LegPhase.CLOSED,
    "cancelled": LegPhase.CLOSED,
    "declined": LegPhase.CLOSED,
    "busy": LegPhase.CLOSED,
    "error": LegPhase.CLOSED,
    "media_incompatible": LegPhase.CLOSED,
    "transport_unreachable": LegPhase.CLOSED,
    "auth_required_unsupported": LegPhase.CLOSED,
    "protocol_error": LegPhase.CLOSED,
}


class CallRegistryOperations(ABC):
    """Call operations implemented directly by the authoritative runtime."""

    def __init__(self, *, clock: Clock | None = None) -> None:
        self.clock = clock if clock is not None else EventLoopClock()
        self.connection_factory: ConnectionFactory | None = None
        self.optional_connection_video: OptionalConnectionVideo | None = None
        self.calls: dict[str, CallSession] = {}
        self.sessions = self.calls
        self._terminating_listeners: set[Callable[[CallSession], None]] = set()
        self.leg_index: dict[str, str] = {}
        self.media_legs: dict[MediaIdentity, MediaLeg] = {}
        self._pending_media_legs: dict[MediaIdentity, tuple[CallSession, str]] = {}
        self.terminated_call_ids: OrderedDict[
            str, tuple[int, CallEventContext | None]
        ] = OrderedDict()
        self._endpoint_registry: Any | None = None
        self.capture_source_identity: Callable[[str, object], None] | None = None
        self.capture_terminal_presentation: Callable[[CallSession], dict[str, Any]] | None = None
        self.leg_driver_factory: Callable[[CallSession, CallLeg], LegDriver | None] | None = None

    @property
    @abstractmethod
    def active(self) -> bool: ...

    @abstractmethod
    def observe_session(self, call_id: str) -> CallSession: ...

    @abstractmethod
    def ensure_session(
        self, call_id: str, *, routing_origin: CallOrigin | None = None,
        routing_permissions: CallPermissions | None = None, participants: CallParticipants | None = None,
        relations: CallRelations | None = None, **metadata: Any,
    ) -> CallSession: ...

    @abstractmethod
    def _publish_terminal_state(self, session: CallSession) -> None: ...

    @abstractmethod
    def endpoint_claim_receipt(self, call_id: str, endpoint_id: str) -> EndpointClaimReceipt | None: ...

    @abstractmethod
    def release_endpoint_claim(self, call_id: str, endpoint_id: str, *, retain_participant: bool = False,
                               receipt: EndpointClaimReceipt | None = None) -> bool: ...

    @abstractmethod
    def release_endpoint_claims(self, call_id: str) -> None: ...

    @abstractmethod
    def claim_endpoint(
        self,
        call_id: str,
        endpoint_id: str,
        *,
        role: str = "endpoint",
        adopt_transport: bool = False,
    ) -> bool: ...

    @abstractmethod
    def retire_endpoint_claim(self, receipt: EndpointClaimReceipt) -> bool: ...

    @abstractmethod
    def _release_endpoint_projection(self, endpoint_id: str, call_id: str) -> bool: ...

    @abstractmethod
    def endpoint_claim_projection(self, endpoint_ids: Iterable[str]) -> dict[str, str]: ...

    @abstractmethod
    def restore_endpoint_claim_projection(self, claims: dict[str, str]) -> None: ...

    @abstractmethod
    def transfer_endpoint_claim(
        self, source_id: str, destination_id: str, endpoint_id: str, *,
        receipt: EndpointClaimReceipt | None = None,
    ) -> None: ...

    @abstractmethod
    def state_operation(self) -> AbstractContextManager[None]:
        """Stage one operation in the concrete registry's committed journal."""
        raise NotImplementedError

    def _set_state(self, session: CallSession, state: str) -> bool:
        """Atomically update the public state and its authoritative phase."""

        accepted, phase = self._resolve_observation(session, state)
        if not accepted:
            return False
        changed = session.apply_observation(state, phase)
        return changed

    @staticmethod
    def _advance_event_context(context: CallEventContext, state: str) -> None:
        if state and state != context.state:
            context.previous_state = context.state
            context.state = state
            context.sequence += 1
        if state == "in_call" and not context.connected_at:
            context.connected_at = time.monotonic()
            context.connected_at_epoch = time.time()
        if state in TERMINAL_STATES:
            context.stop_timing()


    def artifact_for(self, call_id: str, name: str) -> Any | None:
        session = self.get_session(self.resolve_session_id(call_id))
        return getattr(session.artifacts, name) if session is not None else None

    def artifact_items(self, name: str) -> Iterator[tuple[str, Any]]:
        return (
            (call_id, value)
            for call_id, session in self.sessions.items()
            if (value := getattr(session.artifacts, name)) not in (None, False)
        )

    def resource_for(self, call_id: str, kind: str) -> Any | None:
        session = self.get_session(self.resolve_session_id(call_id))
        if session is None:
            return None
        name = f"{kind}:{call_id}"
        return next((r.value for r in session.resources if r.name == name), None)

    def resource_items(self, kind: str) -> Iterator[tuple[str, Any]]:
        marker = f"{kind}:"
        return (
            (resource.name.removeprefix(marker), resource.value)
            for session in self.sessions.values()
            for resource in session.resources
            if resource.name.startswith(marker)
        )





    def bridge_link_for(self, call_id: str) -> str:
        session = self.get_session(call_id)
        return (
            str(session.relations.bridge_dest_call_id or "")
            if session is not None
            else ""
        )

    def bridge_link_items(self) -> Iterator[tuple[str, str]]:
        return (
            (call_id, dest_call_id)
            for call_id in self.sessions
            if (dest_call_id := self.bridge_link_for(call_id))
        )

    def _set_artifact(self, call_id: str, name: str, value: Any) -> None:
        session = self.get_session(call_id)
        if session is None or not session.live:
            raise RuntimeError(f"call session {call_id!r} is unavailable")
        setattr(session.artifacts, name, value)

    def _take_artifact(self, call_id: str, name: str) -> Any | None:
        session = self.get_session(call_id)
        if session is None or session.phase is SessionPhase.TERMINATED:
            return None
        value = getattr(session.artifacts, name)
        setattr(session.artifacts, name, False if isinstance(value, bool) else None)
        return value

    def cache_video_parameter_sets(
        self, call_id: str, parameter_sets: tuple[bytes, ...]
    ) -> None:
        """Cache video configuration on the current call generation."""

        self._set_artifact(call_id, "video_parameter_sets", tuple(parameter_sets))

    def clear_video_parameter_sets(self, call_id: str) -> None:
        """Clear video configuration without mutating a detached projection."""

        self._take_artifact(call_id, "video_parameter_sets")

    def set_pending_invite(self, call_id: str, invite: Any) -> None:
        """Attach an INVITE to the sole current call owner."""

        self._set_artifact(call_id, "pending_invite", invite)
        if self.capture_source_identity is not None:
            self.capture_source_identity(call_id, invite)


    def take_pending_invite(self, call_id: str) -> Any | None:
        """Take an INVITE without mutating a detached compatibility view."""

        return self._take_artifact(call_id, "pending_invite")

    def _retire_observation(self, session: CallSession) -> None:
        """Drop derived indexes after authoritative cleanup completes."""

        call_id = session.call_id
        self._remember_terminated(call_id, generation=session.generation)
        context = session.event_context
        context.terminal_participants = session.participants
        context.terminal_origin = session.routing_origin
        context.terminal_outbound_trunk_id = session.outbound_line
        context.terminal_absorbed_into_call_id = session.absorbed_into_call_id
        context.terminal_absorbed_call_ids = session.absorbed_call_ids
        context.terminal_endpoint_ids = (session.participants.endpoint_ids
            | frozenset(session.endpoint_claims) | (session.termination_participants or frozenset()))
        if self.capture_terminal_presentation is not None:
            context.terminal_presentation = self.capture_terminal_presentation(session)
        self._advance_event_context(context, session.state)
        self.terminated_call_ids[call_id] = (session.generation, context)
        for leg_id in (*session.legs, call_id):
            if self.leg_index.get(leg_id) == call_id:
                self.leg_index.pop(leg_id, None)

    def _remember_terminated(
        self,
        *call_ids: str,
        generation: int = 0,
    ) -> None:
        """Remember terminal calls with deterministic oldest-first eviction."""

        for call_id in call_ids:
            clean_call_id = str(call_id or "").strip()
            if not clean_call_id:
                continue
            previous = self.terminated_call_ids.get(clean_call_id)
            self.terminated_call_ids[clean_call_id] = (
                int(generation), previous[1] if previous is not None else None
            )
            self.terminated_call_ids.move_to_end(clean_call_id)
        while len(self.terminated_call_ids) > MAX_TERMINATED_CALL_IDS:
            self.terminated_call_ids.popitem(last=False)

    def is_terminated_for_endpoint(self, call_id: str, endpoint_id: str) -> bool:
        """Authorize a terminal no-op from the bounded, retired call owner."""
        terminal = self.terminated_call_ids.get(str(call_id or "").strip())
        if terminal is not None and terminal[1] is not None:
            retired = terminal[1]
            if retired.terminal_absorbed_into_call_id:
                return endpoint_id in retired.terminal_endpoint_ids
        if not self.is_terminated(call_id):
            return False
        context = self.event_context(call_id)
        return context is not None and endpoint_id in context.terminal_endpoint_ids

    def is_terminated(
        self,
        call_id: str,
        *,
        generation: int | None = None,
    ) -> bool:
        """Return whether a call generation has already reached terminal state."""

        call_id = str(call_id or "").strip()
        session_id = self.resolve_session_id(call_id)
        current = self.sessions.get(session_id)
        for candidate in (call_id, session_id):
            if candidate not in self.terminated_call_ids:
                continue
            terminal_generation = self.terminated_call_ids[candidate][0]
            if (
                generation is None
                and current is not None
                and current.generation != terminal_generation
            ):
                continue
            if generation is None or terminal_generation == int(generation):
                return True
        return False

    def subscribe_terminating(self, listener: Callable[[CallSession], None]) -> Callable[[], None]:
        """Invalidate live views before cleanup, without a second terminal event."""
        self._terminating_listeners.add(listener)
        return lambda: self._terminating_listeners.discard(listener)

    def notify_terminating(self, session: CallSession) -> None:
        for listener in tuple(self._terminating_listeners):
            try:
                listener(session)
            except Exception:
                _LOGGER.exception("Call termination observer failed")

    def begin_termination(
        self,
        call_id: str,
        intent: TerminationIntent,
        *, preparation: TerminationPreparation | None = None,
    ) -> bool:
        """Atomically claim teardown ownership for a call or one of its legs.

        SIP transports, client watchers and local UI actions may all observe
        the same terminal event.  Exactly one of them may perform teardown;
        later notifications are acknowledgements, not new state transitions.
        """
        call_id = str(call_id or "").strip()
        if not call_id:
            return False
        session_id = self.resolve_session_id(call_id)
        if self.is_terminated(call_id):
            return False
        session = self.sessions.get(session_id)
        if session is not None:
            if not self.claim_termination(
                session_id,
                intent,
                generation=session.generation, preparation=preparation,
            ):
                return False
            for leg_id, owner_id in tuple(self.leg_index.items()):
                if owner_id == session_id:
                    self.leg_index.pop(leg_id, None)
        self._remember_terminated(
            call_id,
            session_id,
            generation=session.generation if session is not None else 0,
        )
        return True

    def bind_endpoint_registry(self, registry: Any | None) -> None:
        """Bind the logical endpoint registry used for atomic busy claims.

        The call registry deliberately depends only on the tiny ``claim_call`` /
        ``release_call`` protocol.  This keeps the SIP session model reusable in
        pure tests while making teardown the single owner of endpoint release.
        """
        if registry is self.endpoint_registry:
            return
        if any(session.endpoint_claims for session in self.sessions.values()):
            self._release_all_endpoint_claims()
        self._bind_endpoint_registry(registry)

    def _release_all_endpoint_claims(self) -> None:
        for session in tuple(self.sessions.values()):
            if session.endpoint_claims:
                self.release_endpoint_claims(session.call_id)

    @committed_operation
    def observe_external_state(self, call_id: str, state: str, *, endpoint_id: str = "",
                               direction: str = "", caller: str = "", callee: str = "") -> bool:
        """Own passive transport observations without overwriting a PBX call."""
        call_id = self.resolve_session_id(str(call_id or "").strip())
        if not call_id:
            return False
        session = self.sessions.get(call_id)
        if session is not None and not session.observation_only:
            return False
        if session is None and state in TERMINAL_STATES and self.is_terminated(call_id):
            return False
        session = session or self.observe_session(call_id)
        session.caller, session.callee = caller or session.caller, callee or session.callee
        if endpoint_id:
            if direction == "outgoing":
                session.update_participants(source_endpoint_id=endpoint_id)
            else:
                session.update_participants(dest_endpoint_id=endpoint_id)
            self.observe_leg(call_id, f"physical:{endpoint_id}", kind=LegKind.ESPHOME, role="esp",
                             endpoint_id=endpoint_id, state=state,
                             generation=session.generation)
        if state in TERMINAL_STATES:
            session.claim_termination(TerminationIntent(observation_cause(CallState(state)), observation=CallState(state)))
            session.apply_observation(state, SessionPhase.TERMINATED)
            self._retire_observation(session)
            self.sessions.pop(call_id, None)
            self._publish_terminal_state(session)
        else:
            self._set_state(session, state)
            session.state_changed()
        return True


    def claim_terminal_summary(self, call_id: str) -> bool:
        """Claim the single Logbook summary emitted for one logical call."""

        call_id = self.observation_session_id(str(call_id or "").strip())
        context = self.event_context(call_id)
        if context is None or context.terminal_summary_claimed:
            return False
        context.terminal_summary_claimed = True
        return True

    def event_context(self, call_id: str) -> CallEventContext | None:
        """Return the current automation event context for a call or leg."""
        call_id = self.observation_session_id(str(call_id or "").strip())
        session = self.sessions.get(call_id)
        if session is not None:
            return session.event_context
        terminal = self.terminated_call_ids.get(call_id)
        return terminal[1] if terminal is not None else None

    def record_route(
        self,
        call_id: str,
        *,
        action: str,
        destination: str = "",
        source: str = "automation",
        reason: TerminalReason | None = None,
    ) -> list[dict[str, Any]]:
        """Append one bounded routing decision to the call history."""
        call_id = self.resolve_session_id(str(call_id or "").strip())
        session = self.sessions.get(call_id)
        if session is None:
            session = self.observe_session(call_id)
        context = session.event_context
        from ...core.transactions import preserve
        preserve(context, "route_hops", "route_history")
        if str(action or "").strip() in {"forward", "bridge"}:
            context.route_hops += 1
        context.route_history = [*context.route_history[-7:],
            {
                "action": str(action or "").strip(),
                "destination": str(destination or "").strip(),
                "source": str(source or "automation").strip(),
                **({"reason": reason.value} if reason is not None else {}),
            }
        ]
        if reason is not None and session.live:
            from .activity import CallActivityKind
            session.journal_activity(CallActivityKind.ATTEMPT_FAILED, cause=reason,
                                     **{key: context.route_history[-1][key] for key in ("destination", "source")})
        session.revision += 1
        return [dict(item) for item in context.route_history]

    @committed_operation
    def _apply_call_facts(
        self, session: CallSession, *, ingress: str | None = None, origin: str | None = None,
        inbound_trunk_id: str | None = None, policy_endpoint_ids: Collection[str] | None = None,
        registration_only_caller: str | None = None, endpoint_id: str | None = None,
        source_endpoint_id: str | None = None, dest_endpoint_id: str | None = None,
        target_endpoint_id: str | None = None, ring_endpoint_ids: Collection[str] | None = None,
        source_call_id: str | None = None, bridge_dest_call_id: str | None = None,
        media_client_id: str | None = None, source_media_client_id: str | None = None,
    ) -> None:
        """Apply explicit owner inputs while preserving all omitted routing facts."""
        if any(value is not None for value in (ingress, origin, inbound_trunk_id, policy_endpoint_ids, registration_only_caller)):
            previous = session.routing_origin
            permissions = session.routing_permissions
            if isinstance(policy_endpoint_ids, str):
                raise TypeError("Permission subjects must be endpoint identities")
            session.set_routing(
                origin=replace(previous, ingress=previous.ingress if ingress is None else ingress,
                    origin=previous.origin if origin is None else origin,
                    inbound_trunk_id=previous.inbound_trunk_id if inbound_trunk_id is None else inbound_trunk_id),
                permissions=CallPermissions(
                    permissions.endpoint_ids if policy_endpoint_ids is None else tuple(policy_endpoint_ids),
                    permissions.registration_only_caller if registration_only_caller is None else registration_only_caller),
            )
        session.update_participants(endpoint_id=endpoint_id, source_endpoint_id=source_endpoint_id,
            dest_endpoint_id=dest_endpoint_id, target_endpoint_id=target_endpoint_id,
            ring_endpoint_ids=ring_endpoint_ids)
        session.relate_calls(source_call_id=source_call_id, bridge_dest_call_id=bridge_dest_call_id)
        if source_call_id:
            source = self.get_session(self.resolve_session_id(source_call_id))
            if source is not None and source is not session:
                session.inherit_routing(source)
        if media_client_id is not None:
            if media_client_id or session.participants.endpoint_id:
                session.bind_media_owner(session.participants.endpoint_id, media_client_id)
        if source_media_client_id is not None:
            if source_media_client_id or session.participants.source_endpoint_id:
                session.bind_media_owner(session.participants.source_endpoint_id, source_media_client_id)

    def upsert(
        self, call_id: str, *, state: CallState | str,
        caller: str = "", callee: str = "", route_kind: str = "",
        ingress: str = "", origin: str = "", owner: str = "",
        inbound_trunk_id: str | None = None, policy_endpoint_ids: Collection[str] | None = None, registration_only_caller: str | None = None,
        endpoint_id: str | None = None, source_endpoint_id: str | None = None, dest_endpoint_id: str | None = None,
        target_endpoint_id: str | None = None, ring_endpoint_ids: Collection[str] | None = None, source_call_id: str | None = None,
        bridge_dest_call_id: str | None = None, media_client_id: str | None = None, source_media_client_id: str | None = None,
        route_ringing_timeout: float | None | _Unchanged = _UNCHANGED, application_ringing_owned: bool | _Unchanged = _UNCHANGED,
        outbound_trunk_id: str | _Unchanged = _UNCHANGED,
        **metadata: Any,
    ) -> CallSession:
        """Materialise one call through the core with closed observation/fact inputs."""
        observation = CallState(state)
        if observation in TERMINAL_STATES or observation in {CallState.TERMINATING, CallState.TERMINATED}:
            raise ValueError("A terminal call requires TerminationIntent")
        protected = PROTECTED_CALL_KEYS.intersection(metadata)
        if protected:
            raise TypeError("Call facts require their owner API: " + ", ".join(sorted(protected)))
        session = self.ensure_session(call_id)
        operation = session.executor.admit("materialize")
        def publish() -> CallSession:
            session.materialize()
            session.configure_policy(ringing_timeout=route_ringing_timeout,
                application_ringing_owned=application_ringing_owned, outbound_trunk_id=outbound_trunk_id)
            self._apply_call_facts(session, ingress=ingress or None, origin=origin or None,
                inbound_trunk_id=inbound_trunk_id, policy_endpoint_ids=policy_endpoint_ids,
                registration_only_caller=registration_only_caller, endpoint_id=endpoint_id,
                source_endpoint_id=source_endpoint_id, dest_endpoint_id=dest_endpoint_id,
                target_endpoint_id=target_endpoint_id, ring_endpoint_ids=ring_endpoint_ids,
                source_call_id=source_call_id, bridge_dest_call_id=bridge_dest_call_id,
                media_client_id=media_client_id, source_media_client_id=source_media_client_id)
            self._set_state(session, observation)
            if owner:
                session.describe_owner(owner)
            if caller:
                session.caller = caller
            if callee:
                session.callee = callee
            if route_kind:
                session.route_kind = route_kind
            session.update_metadata(**{key: value for key, value in metadata.items()
                                       if value not in (None, "")})
            session.revision += 1
            session.state_changed()
            return session
        try:
            return operation.commit(publish)
        finally:
            operation.finish()

    @committed_operation
    def transition(
        self, /, call_id: str, *, state: CallState | str = "",
        owner: str | None = None, caller: str = "", callee: str = "", route_kind: str = "",
        expected_revision: int | None = None, expected_generation: int | None = None,
        expected_control: object | None = None, control: CallControl | None = None,
        ingress: str | None = None, origin: str | None = None, inbound_trunk_id: str | None = None, policy_endpoint_ids: Collection[str] | None = None,
        registration_only_caller: str | None = None, endpoint_id: str | None = None, source_endpoint_id: str | None = None,
        dest_endpoint_id: str | None = None, target_endpoint_id: str | None = None, ring_endpoint_ids: Collection[str] | None = None,
        source_call_id: str | None = None, bridge_dest_call_id: str | None = None,
        media_client_id: str | None = None, source_media_client_id: str | None = None,
        route_ringing_timeout: float | None | _Unchanged = _UNCHANGED, application_ringing_owned: bool | _Unchanged = _UNCHANGED,
        outbound_trunk_id: str | _Unchanged = _UNCHANGED, **metadata: Any,
    ) -> CallSession | None:
        """Admit one synchronous owner mutation; asynchronous results carry control."""
        observation = CallState(state) if state else None
        protected = PROTECTED_CALL_KEYS.intersection(metadata)
        if protected:
            raise TypeError("Call facts require their owner API: " + ", ".join(sorted(protected)))
        session = self.sessions.get(self.resolve_session_id(str(call_id or "").strip()))
        if session is None or not session.live or session.absorbed_into_call_id:
            return None
        if expected_revision is not None and session.revision != int(expected_revision):
            return None
        if expected_generation is not None and session.generation != int(expected_generation):
            return None
        if expected_control is not None and session.control is not expected_control:
            return None
        operation = session.executor.admit("transition")
        def publish() -> CallSession | None:
            if observation is not None:
                accepted, phase = self._resolve_observation(session, observation)
                if not accepted:
                    return None
                session.apply_observation(observation, phase)
            if owner is not None:
                session.describe_owner(owner)
            if control is not None:
                session.restore_control(control)
            if caller:
                session.caller = caller
            if callee:
                session.callee = callee
            if route_kind:
                session.route_kind = route_kind
            session.configure_policy(ringing_timeout=route_ringing_timeout,
                application_ringing_owned=application_ringing_owned, outbound_trunk_id=outbound_trunk_id)
            self._apply_call_facts(session, ingress=ingress, origin=origin,
                inbound_trunk_id=inbound_trunk_id, policy_endpoint_ids=policy_endpoint_ids,
                registration_only_caller=registration_only_caller, endpoint_id=endpoint_id,
                source_endpoint_id=source_endpoint_id, dest_endpoint_id=dest_endpoint_id,
                target_endpoint_id=target_endpoint_id, ring_endpoint_ids=ring_endpoint_ids,
                source_call_id=source_call_id, bridge_dest_call_id=bridge_dest_call_id,
                media_client_id=media_client_id, source_media_client_id=source_media_client_id)
            session.update_metadata(**{key: value for key, value in metadata.items()
                                       if value not in (None, "")})
            session.revision += 1
            session.state_changed()
            return session
        try:
            return operation.commit(publish)
        finally:
            operation.finish()

    def is_current(
        self,
        call_id: str,
        *,
        revision: int,
        generation: int | None = None,
        control: object | None = None,
    ) -> bool:
        """Return whether an asynchronous callback still owns this revision."""
        session = self.sessions.get(self.resolve_session_id(str(call_id or "").strip()))
        return bool(
            session is not None
            and session.live
            and not session.absorbed_into_call_id
            and session.revision == int(revision)
            and (generation is None or session.generation == int(generation))
            and (control is None or session.control is control)
        )

    def current_generation(self, call_id: str) -> int | None:
        """Read a live generation without creating a session or publishing events."""
        session = self.sessions.get(self.resolve_session_id(call_id))
        if session is None or not self.is_generation_current(call_id, session.generation):
            return None
        return session.generation

    def is_generation_current(self, call_id: str, generation: int) -> bool:
        """Return whether an async operation still belongs to a live call."""

        session_id = self.resolve_session_id(str(call_id or "").strip())
        session = self.sessions.get(session_id)
        return bool(
            session is not None
            and session.generation == int(generation)
            and session.live
            and not session.absorbed_into_call_id
            and not self.is_terminated(call_id, generation=generation)
        )

    @committed_operation
    def add_leg(
        self,
        /,
        call_id: str,
        leg_id: str,
        *,
        role: LegRole,
        kind: LegKind,
        state: str = "",
        sip_call_id: str = "",
        selection: DestinationSelection | None = None,
        endpoint_id: str = "",
        **metadata: Any,
    ) -> CallLeg:
        session = self.sessions.get(call_id)
        if session is None:
            session = self.upsert(call_id, state=state or CallState.NEW,
                                  endpoint_id=endpoint_id or None, **metadata)
        else:
            clean_metadata = {
                key: value for key, value in metadata.items() if value not in (None, "")
            }
            if any(
                session.metadata.get(key) != value
                for key, value in clean_metadata.items()
            ):
                session.update_metadata(**clean_metadata)
                session.revision += 1
        self.observe_leg(
            call_id,
            leg_id,
            kind=kind,
            role=role,
            state=state,
            sip_call_id=sip_call_id,
            endpoint_id=endpoint_id,
            generation=session.generation,
        )
        leg = session.legs[leg_id]
        leg.role = role
        if selection is not None:
            leg.selection = selection
        self.leg_index[leg_id] = call_id
        session.revision += 1
        return leg

    def remove_leg(self, call_id: str, leg_id: str) -> CallLeg | None:
        """Remove one destination leg without ending its source call."""
        session_id = self.resolve_session_id(call_id)
        session = self.sessions.get(session_id)
        if session is None:
            return None
        leg = session.legs.get(leg_id)
        if leg is not None and self.release_leg(
            session_id,
            leg_id,
            expected=leg, generation=session.generation,
        ):
            if self.leg_index.get(leg_id) == session_id:
                self.leg_index.pop(leg_id, None)
            session.revision += 1
            return leg
        return None

    def move_participation(self, source: CallSession,
                           target: CallSession, leg: CallLeg) -> CallLeg:
        """Atomically reparent one permanent leg, its media index and grant.

        Claims and conversation roles are the enclosing topology operation's
        policy. This move preserves the existing driver and lifetime task.
        """
        from ...core.transactions import on_rollback, preserve

        if (source is target or self.sessions.get(source.call_id) is not source
                or self.sessions.get(target.call_id) is not target
                or not source.live or not target.live
                or source.absorbed_into_call_id or target.absorbed_into_call_id
                or source.legs.get(leg.leg_id) is not leg
                or leg.phase in {LegPhase.CLOSING, LegPhase.CLOSED}):
            raise RuntimeError("The selected participation is not transferable")
        if leg.leg_id in target.legs:
            raise RuntimeError("The target already contains this participation identity")
        media = leg.media
        new_identity = self._media_identity(target.call_id, leg.leg_id)
        if media is not None:
            if self.media_legs.get(media.identity) is not media or media.closed:
                raise RuntimeError("The selected permanent media owner is unavailable")
            conflict = self.media_legs.get(new_identity)
            if conflict is not None and conflict is not media:
                raise RuntimeError("The target already contains another media owner")
        with source.mutation_transaction(target):
            if media is not None and media.identity != new_identity:
                old_identity = media.identity
                preserve(media, "identity", "on_close")
                def restore_index() -> None:
                    if self.media_legs.get(new_identity) is media:
                        self.media_legs.pop(new_identity, None)
                    current = self.media_legs.get(old_identity)
                    if current is None or current is media:
                        self.media_legs[old_identity] = media
                on_rollback(restore_index)
                self._promote_leg_media(old_identity)
                self.media_legs.pop(old_identity)
                media.identity = new_identity
                self.media_legs[new_identity] = media
            if source.release_leg(leg.leg_id) is not leg:
                raise RuntimeError("The source participation changed before commit")
            target.add_leg(leg)
            self.leg_index[leg.leg_id] = target.call_id
            source.move_participation_grants_to(target, leg)
            source.revision += 1
            target.revision += 1
            source.state_changed()
            target.state_changed()
        return leg

    async def close_leg(
        self,
        call_id: str,
        leg_id: str | CallLeg,
        *,
        reason: str,
    ) -> bool:
        """Close one failed fork leg without escaping session ownership."""

        session_id = self.resolve_session_id(call_id)
        session = self.sessions.get(session_id)
        if session is None or not session.live:
            return False
        current_leg = leg_id if isinstance(leg_id, CallLeg) else session.legs.get(leg_id)
        if current_leg is None:
            return False
        return await self._retire_leg(session, current_leg, reason=reason, membership=False)

    async def retire_participation(
        self, session: CallSession, leg: CallLeg, *, reason: str,
    ) -> bool:
        """Retire the captured membership, claim and link as one core mutation.

        Closing a still-pending offer deliberately keeps its Dial's account
        claim. An adopted participant instead releases its membership and,
        when it was the last live leg for that account, its captured claim.
        """
        return await self._retire_leg(session, leg, reason=reason, membership=True)

    async def _retire_leg(
        self, session: CallSession, current_leg: CallLeg, *, reason: str,
        membership: bool,
    ) -> bool:
        session_id, leg_id = session.call_id, current_leg.leg_id
        if (self.sessions.get(session_id) is not session or not session.live
                or session.legs.get(leg_id) is not current_leg):
            return False
        endpoint_id = current_leg.endpoint_id
        claim_name = f"endpoint_claim:{endpoint_id}"
        captured_claim = next((resource for resource in session.resources
                               if resource.name == claim_name), None)
        operation = session.executor.admit("retire-leg", scope=f"leg:{id(current_leg)}", replace=True)
        watcher = current_leg.driver.lifetime_task if current_leg.driver is not None else None
        try:
            if watcher is not None:
                session.release_task(watcher)
                if watcher is not asyncio.current_task() and not watcher.done():
                    watcher.cancel()
                    await asyncio.gather(watcher, return_exceptions=True)
            # The original operation is re-admitted after its captured watcher
            # drains. Reusing the leg ID cannot authorize removal of a successor.
            if not operation.current or session.legs.get(leg_id) is not current_leg:
                return False
            def retire() -> ManagedResource:
                leg = self.remove_leg(session_id, leg_id)
                if leg is not current_leg:
                    raise RuntimeError("The admitted participation changed during retirement")
                self.detach_retired_leg_media(session, leg)
                if membership:
                    if session.relations.bridge_dest_call_id == leg_id:
                        session.relate_calls(bridge_dest_call_id="")
                    grants = session.controllers.document_grants
                    retained = tuple(grant for grant in grants if grant.leg is not current_leg)
                    if retained != grants:
                        session._controllers = replace(session.controllers, document_grants=retained)
                    has_participant = any(
                        other.endpoint_id == endpoint_id
                        and other.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}
                        for other in session.legs.values()
                    )
                    current_claim = next((resource for resource in session.resources
                                          if resource.name == claim_name), None)
                    if (endpoint_id and not has_participant and captured_claim is not None
                            and current_claim is captured_claim):
                        self.release_endpoint_claim(session_id, endpoint_id)
                return session.add_resource(
                    f"retiring_leg:{leg_id}:{id(leg):x}",
                    leg,
                    lambda _terminal_reason: leg.close(reason),
                    stage=CleanupStage.LEG,
                )

            retirement = operation.commit(retire)
            try:
                await retirement.close(reason)
            finally:
                if session.live:
                    session.release_resource(retirement.name, value=current_leg)
            return True
        finally:
            operation.finish()




    def attach_media(
        self,
        call_id: str,
        media: dict[str, Any],
        *,
        provisional: bool = False,
    ) -> None:
        session_id = self.resolve_session_id(str(call_id or "").strip())
        session = self.sessions.get(session_id)
        prefix = "preanswered" if provisional else "softphone_media"
        if session is None:
            raise RuntimeError(f"call session {call_id!r} is unavailable")
        resource_name = f"{prefix}:{call_id}"

        def _release_media(_reason: str) -> None:
            release_media_reservation(media)

        self.own_resource(
            session_id,
            resource_name,
            media,
            _release_media,
            stage=CleanupStage.RESERVATION,
            generation=session.generation,
        )

    def update_media(
        self,
        call_id: str,
        *,
        provisional: bool = False,
        **values: Any,
    ) -> bool:
        """Update an owned media record without mutating a detached view."""

        media = self.resource_for(
            call_id, "preanswered" if provisional else "softphone_media"
        )
        if not isinstance(media, dict):
            return False
        media.update(values)
        return True

    def resolve_session_id(self, call_id: str) -> str:
        """Resolve a protocol leg; public control must use control_session."""
        return self.leg_index.get(call_id, call_id)


    def observation_session_id(self, call_id: str) -> str:
        if call_id in self.sessions:
            return call_id
        terminal = self.terminated_call_ids.get(call_id)
        if (terminal is not None and terminal[1] is not None
                and terminal[1].terminal_absorbed_into_call_id):
            return call_id
        return self.resolve_session_id(call_id)

    def absorbed_into_call_id(self, call_id: str) -> str:
        """Read explicit correlation without redirecting an obsolete command."""
        call_id = str(call_id or "").strip()
        direct = self.sessions.get(call_id)
        if direct is not None:
            return direct.absorbed_into_call_id
        terminal = self.terminated_call_ids.get(call_id)
        if terminal is not None and terminal[1] is not None:
            retained_id = terminal[1].terminal_absorbed_into_call_id
            if retained_id:
                return str(retained_id)
        retained = self.sessions.get(self.resolve_session_id(call_id))
        if retained is not None and call_id in retained.absorbed_call_ids:
            return retained.call_id
        return ""

    def control_session(self, call_id: str) -> CallSession | None:
        """Resolve commands while refusing absorbed public call identities."""
        call_id = str(call_id or "").strip()
        if self.absorbed_into_call_id(call_id):
            return None
        return self.get_session(self.resolve_session_id(call_id))

    def adopt_event_observation(self, provisional_call_id: str, call_id: str) -> bool:
        """Attach an ESP state-only observation to its materialised SIP call."""

        provisional_id = str(provisional_call_id or "").strip()
        session_id = self.resolve_session_id(str(call_id or "").strip())
        if not provisional_id or not session_id or provisional_id == session_id:
            return False
        observation = self.sessions.get(provisional_id)
        session = self.sessions.get(session_id)
        if (
            observation is None
            or observation.observation_only is not True
            or session is None
        ):
            return False
        # The SIP session owns control state and sequence. A previously
        # observed physical call contributes only its identity alias.
        self.sessions.pop(provisional_id, None)
        self.leg_index[provisional_id] = session_id
        return True

    def bind_controller(
        self,
        call_id: str,
        *,
        context: Any | None = None,
        user_id: str = "",
        endpoint_id: str = "",
    ) -> CallSession:
        """Bind one logical call to its initiating HA user and context.

        The user identity is deliberately sticky for the whole call.  A later
        browser reconnect may reclaim media only as that same user; it cannot
        silently transfer a microphone or camera to another authenticated HA
        session.  A local browser-to-browser call instead owns one sticky user
        per endpoint leg, allowing two tablets with different HA users to talk
        without granting either user access to the other leg. Internal
        automations still retain their original HA Context so lifecycle events
        preserve trace/parent provenance.
        """

        session_id = self.resolve_session_id(str(call_id or "").strip())
        session = self.sessions.get(session_id)
        if session is None:
            raise ValueError(f"unknown call_id {call_id!r}")
        requested_user_id = str(
            user_id or getattr(context, "user_id", "") or ""
        ).strip()
        requested_endpoint_id = str(endpoint_id or "").strip()
        # A retained browser can leave a local connection for a SIP destination
        # or application. Its participant user survives that transport change.
        scoped = bool(requested_endpoint_id and (
            session.controllers.scoped
        ))
        if scoped:
            controllers = dict(session.controllers.endpoint_user_ids)
            current_user_id = str(controllers.get(requested_endpoint_id) or "").strip()
        else:
            current_user_id = str(
                session.controllers.user_id
            ).strip()
        if (
            current_user_id
            and requested_user_id
            and current_user_id != requested_user_id
        ):
            raise ValueError(
                f"call_id {session_id}"
                + (f" endpoint {requested_endpoint_id}" if scoped else "")
                + " is already controlled by another HA user"
            )
        changed = False
        if requested_user_id and not current_user_id:
            if scoped:
                controllers[requested_endpoint_id] = requested_user_id
                session.set_controllers(replace(session.controllers, endpoint_users=tuple(sorted(controllers.items())), scoped=True))
            else:
                session.set_controllers(replace(session.controllers, user_id=requested_user_id))
            changed = True
        if context is not None and session.controllers.context is None:
            session.set_controllers(replace(session.controllers, context=context))
            changed = True
        if changed:
            session.revision += 1
        return session

    def scope_controllers_by_endpoint(
        self,
        call_id: str,
        source_endpoint_id: str,
    ) -> CallSession:
        """Transfer a single-phone controller into endpoint-scoped ownership."""

        session_id = self.resolve_session_id(str(call_id or "").strip())
        session = self.sessions.get(session_id)
        if session is None:
            raise ValueError(f"unknown call_id {call_id!r}")
        endpoint_id = str(source_endpoint_id or "").strip()
        if not endpoint_id:
            raise ValueError("source_endpoint_id must not be empty")
        # Metadata snapshots are shallow. Publish a new ownership map so a
        # failed SessionHandoff can restore the preceding participants exactly.
        controllers = dict(session.controllers.endpoint_user_ids)
        controller_user_id = str(
            session.controllers.user_id
        ).strip()
        current = str(controllers.get(endpoint_id) or "").strip()
        if controller_user_id and current and current != controller_user_id:
            raise ValueError(
                f"call_id {session_id} endpoint {endpoint_id} "
                "is already controlled by another HA user"
            )
        if controller_user_id:
            controllers[endpoint_id] = controller_user_id
        session.set_controllers(replace(session.controllers, endpoint_users=tuple(sorted(controllers.items())), scoped=True))
        session.set_controllers(replace(session.controllers, user_id="", scoped=True))
        session.revision += 1
        return session

    @committed_operation
    def bind_document_controller(
        self, session: CallSession, leg: CallLeg, *, document_id: str, user_id: str,
    ) -> CallDocumentControllerBinding:
        """Bind an authenticated principal to the captured admitted participation."""
        if self.control_session(session.call_id) is not session or not session.live:
            raise ValueError("The document call is not current")
        if any(not isinstance(value, str) or not value.strip()
               for value in (leg.leg_id, document_id, user_id)):
            raise ValueError("A document controller requires leg, document and user identities")
        if (session.legs.get(leg.leg_id) is not leg or leg.phase in {LegPhase.CLOSING, LegPhase.CLOSED}
                or leg.media_client_id != document_id or leg.endpoint_id not in session.endpoint_claims):
            raise ValueError("The document does not own this live participation")
        previous = session.controllers.document_grant_for(leg.leg_id)
        if (previous is not None and previous.leg is leg and previous.document_id == document_id
                and previous.user_id != user_id):
            raise ValueError("The document participation is already controlled by another HA user")
        grant = CallDocumentControllerGrant(leg, document_id, user_id)
        session.set_controllers(replace(session.controllers, document_grants=tuple(
            item for item in session.controllers.document_grants if item is not previous) + (grant,)))
        session.revision += 1
        return CallDocumentControllerBinding(session, grant, previous)

    @committed_operation
    def restore_document_controller(self, binding: CallDocumentControllerBinding) -> bool:
        """Undo only the captured grant, preserving other legs and successors."""
        if not isinstance(binding, CallDocumentControllerBinding):
            raise TypeError("Document rollback requires its exact binding receipt")
        session, grant = binding.session, binding.grant
        if (self.get_session(session.call_id) is not session or not session.live
                or session.controllers.document_grant_for(grant.leg.leg_id) is not grant):
            return False
        grants = tuple(item for item in session.controllers.document_grants if item is not grant)
        if binding.previous is not None:
            grants += (binding.previous,)
        session.set_controllers(replace(session.controllers, document_grants=grants))
        session.revision += 1
        return True

    def ha_context(self, call_id: str) -> Any | None:
        """Return the original HA Context for a call or one of its legs."""

        session = self.sessions.get(self.resolve_session_id(str(call_id or "").strip()))
        return session.controllers.context if session is not None else None

    def bridge_for(self, call_id: str) -> tuple[str, str]:
        if dest_call_id := self.bridge_link_for(call_id):
            return call_id, dest_call_id
        for source, session in self.sessions.items():
            if self.bridge_link_for(source) == call_id:
                return source, call_id
        return "", ""

    async def terminate_call_wait(
        self,
        call_id: str,
        *,
        reason: TerminalReason | None = None,
        intent: TerminationIntent | None = None,
        detail: str = "",
        generation: int | None = None,
        preparation: TerminationPreparation | None = None,
    ) -> CallSession | None:
        """Request cleanup, awaiting its barrier unless this task participates in it."""

        session_id = self.resolve_session_id(str(call_id or "").strip())
        session = self.get_session(session_id, generation=generation)
        barrier = None
        if session is not None:
            terminal_intent = intent or session.termination_intent or TerminationIntent(
                reason if reason is not None else TerminalReason.CANCELLED,
                detail=detail if reason is not None else "removed",
            )
            barrier = self.request_termination(
                session_id,
                terminal_intent,
                generation=session.generation, preparation=preparation,
            )
        removed = session
        if barrier is not None:
            if session is not None and session.cleanup_waits_for(
                asyncio.current_task()
            ):
                # An owned lifecycle task may handle its cancellation by
                # requesting the same terminal outcome. Waiting here would
                # form a cycle: the barrier waits for this task while this
                # task waits for the barrier. The authoritative cleanup is
                # already running and remains the sole resource owner.
                return removed
            await async_wait_for_cleanup(barrier)
        return removed


    def clear_runtime(self) -> None:
        if self.calls:
            raise RuntimeError("cannot clear projection before PBX shutdown")
        self._release_all_endpoint_claims()
        self.sessions.clear()
        self.leg_index.clear()
        self.terminated_call_ids.clear()

    def active_count(self, *, include_browser_phone: bool = True) -> int:
        count = 0
        for session in self.sessions.values():
            if not session.live or session.absorbed_into_call_id or session.observation_only:
                continue
            if include_browser_phone or not any(
                leg.kind is LegKind.BROWSER for leg in session.legs.values()
            ):
                count += 1
        return count

    def get_session(
        self,
        call_id: str,
        *,
        generation: int | None = None,
    ) -> CallSession | None:
        session = self.calls.get(str(call_id or "").strip())
        if session is None or (
            generation is not None and session.generation != int(generation)
        ):
            return None
        return session

    def _bind_endpoint_registry(self, registry: Any | None) -> None:
        """Bind the phone directory used by session-owned busy claims."""

        if registry is self._endpoint_registry:
            return
        if any(session.endpoint_claims for session in self.calls.values()):
            raise RuntimeError(
                "cannot replace endpoint registry while calls are active"
            )
        self._endpoint_registry = registry

    @property
    def endpoint_registry(self) -> Any | None:
        return self._endpoint_registry

    @staticmethod
    def _media_identity(call_id: str, leg_id: str) -> MediaIdentity:
        # A SIP wire Call-ID identifies a dialog across session reparenting.
        # Browser/local IDs identify an endpoint, which may have several calls.
        identity = str(leg_id or "").strip()
        return (str(call_id), identity) if identity.startswith(("browser:", "local:")) else identity

    def _promote_leg_media(self, identity: MediaIdentity) -> None:
        from ...core.transactions import on_rollback
        pending = self._pending_media_legs.get(identity)
        if pending is not None:
            session, name = pending
            media = self.media_legs.get(identity)
            resource = next((item for item in session.resources
                             if item.name == name and item.value is media), None)
            position = session.resources.index(resource) if resource is not None else 0

            def restore_reservation() -> None:
                if not session.live or self.media_legs.get(identity) is not media:
                    return
                self._pending_media_legs[identity] = pending
                if resource is not None and not any(item is resource for item in session.resources):
                    session.resources.insert(min(position, len(session.resources)), resource)

            on_rollback(restore_reservation)
            self._pending_media_legs.pop(identity)
            session.release_resource(name, value=media)

    def detach_unowned_media(self, session: CallSession, media: MediaLeg | None) -> bool:
        """Transfer this captured media allocation from discovery into its retirement."""
        from ...core.transactions import on_rollback
        if media is None or self.media_legs.get(media.identity) is not media:
            return False
        if any(current.media is media for owner in self.sessions.values()
               for current in owner.legs.values()):
            raise RuntimeError("A live participation still owns the retiring media")
        identity = media.identity
        self._promote_leg_media(identity)

        def restore() -> None:
            if session.live and identity not in self.media_legs:
                self.media_legs[identity] = media

        on_rollback(restore)
        self.media_legs.pop(identity)
        return True

    def detach_retired_leg_media(self, session: CallSession, leg: CallLeg) -> bool:
        """Remove a retired owner from discovery before its asynchronous drain.

        Retirement still owns the captured MediaLeg and streams. A new
        participation with the same account/leg key receives a fresh owner.
        """
        return self.detach_unowned_media(session, leg.media)

    def own_resource(
        self,
        call_id: str,
        name: str,
        value: Any,
        closer: Callable[[str], Awaitable[None] | None] | None,
        *,
        stage: CleanupStage = CleanupStage.RESERVATION,
        generation: int | None = None,
    ) -> bool:
        """Transfer one concrete call resource to its authoritative session."""

        session = self.get_session(call_id, generation=generation)
        if session is None or not session.live:
            return False
        current = next(
            (resource for resource in session.resources if resource.name == name),
            None,
        )
        if current is not None:
            if current.value is value:
                return True
            raise ValueError(f"duplicate PBX resource {name!r}")
        session.add_resource(name, value, closer, stage=stage)
        return True

    def release_resource(
        self,
        call_id: str,
        name: str,
        *,
        value: Any | None = None,
        generation: int | None = None,
    ) -> bool:
        """Transfer one concrete resource to an explicit cleanup path."""

        session = self.get_session(call_id, generation=generation)
        if session is None or session.phase is SessionPhase.TERMINATED:
            return False
        return session.release_resource(name, value=value) is not None

    def release_leg(
        self,
        call_id: str,
        leg_id: str,
        *,
        expected: CallLeg | None = None,
        generation: int | None = None,
    ) -> bool:
        """Transfer a leg out of the session before an explicit cleanup."""

        session = self.get_session(call_id, generation=generation)
        if session is None or session.phase is SessionPhase.TERMINATED:
            return False
        released = session.release_leg(leg_id, expected=expected) is not None
        if released:
            session.state_changed()
        return released

    def request_termination(
        self,
        call_id: str,
        intent: TerminationIntent,
        *,
        generation: int | None = None,
        preparation: TerminationPreparation | None = None,
    ) -> asyncio.Task[SessionTerminationResult] | None:
        """Make a synchronous terminal decision own one cleanup barrier."""

        session = self.get_session(call_id, generation=generation)
        if session is None:
            return None
        return session.start_termination(intent, preparation=preparation)

    def claim_termination(
        self,
        call_id: str,
        intent: TerminationIntent,
        *,
        generation: int | None = None,
        preparation: TerminationPreparation | None = None,
    ) -> bool:
        """Claim one terminal transition before legacy adapter handoff."""

        session = self.get_session(call_id, generation=generation)
        if session is None:
            return False
        return session.claim_termination(intent, preparation=preparation)

    def _resolve_observation(
        self,
        session: CallSession,
        state: str,
    ) -> tuple[bool, SessionPhase | None]:
        """Resolve an accepted public observation to its authoritative phase."""

        observation = CallState(state)
        next_phase = _PUBLIC_PHASES.get(observation)
        if next_phase is None:
            # Terminal outcomes are projections of an admitted termination,
            # not a bypass for changing an active call's lifecycle.
            if observation in {CallState.TERMINATING, CallState.TERMINATED}:
                return (session.termination_intent is not None), None
            return (session.termination_intent is not None), None
        if session.phase is next_phase:
            return True, next_phase
        if next_phase in _OBSERVED_PHASE_TRANSITIONS.get(session.phase, frozenset()):
            return True, next_phase
        _LOGGER.debug(
            "Ignoring stale PBX call phase call_id=%s generation=%s "
            "current=%s observed=%s",
            session.call_id,
            session.generation,
            session.phase.value,
            next_phase.value,
        )
        return False, None

    @committed_operation
    def observe_leg(
        self,
        call_id: str,
        leg_id: str | CallLeg,
        *,
        role: str,
        kind: LegKind | None = None,
        state: str = "",
        sip_call_id: str = "",
        endpoint_id: str = "",
        projects_account: bool = False,
        bind_signaling: Callable[[CallLeg], None] | None = None,
        media: Any | None = None,
        closer: Callable[[str], Awaitable[None] | None] | None = None,
        generation: int | None = None,
        cause: TerminalReason | None = None,
        termination_intent: TerminationIntent | None = None,
        selection: DestinationSelection | None = None,
        offer_peer_leg_id: str | None = None,
    ) -> bool:
        """Admit a typed identity, or update the captured current participation."""

        if termination_intent is not None:
            if not isinstance(termination_intent, TerminationIntent):
                raise TypeError("A participant decision requires TerminationIntent")
            if cause is not None and cause is not termination_intent.reason:
                raise ValueError("A participant observation cannot change its terminal decision")
            cause = termination_intent.reason
        observation = CallState(state) if state else None
        session = self.get_session(call_id, generation=generation)
        if session is None or not session.live:
            return False
        captured = leg_id if isinstance(leg_id, CallLeg) else None
        clean_leg_id = captured.leg_id if captured is not None else str(leg_id or "").strip()
        if not clean_leg_id:
            return False
        leg = session.legs.get(clean_leg_id)
        if captured is not None and leg is not captured:
            return False
        if (offer_peer_leg_id is not None
                and (offer_peer_leg_id == clean_leg_id
                     or offer_peer_leg_id and offer_peer_leg_id not in session.legs)):
            raise ValueError("An offer must identify its admitted peer participation")
        if leg is not None and kind is not None and leg.kind is not kind:
            raise ValueError("A current participation cannot change kind")
        if leg is not None:
            if media is not None and leg.media is not None and leg.media is not media:
                raise ValueError("A current participation cannot replace its media owner")
        if leg is None:
            if kind is None:
                raise ValueError("A new participation requires an explicit kind")
            leg = session.add_leg(
                CallLeg(
                    leg_id=clean_leg_id,
                    kind=kind,
                    endpoint_id=str(endpoint_id or "").strip(),
                    sip_call_id=sip_call_id or (clean_leg_id if kind in {LegKind.SIP, LegKind.TRUNK} else ""),
                    media=media,
                    role=str(role or ""),
                    _observation=observation or CallState.NEW,
                    closer=closer,
                )
            )
        if observation is not None and (next_phase := _PUBLIC_LEG_PHASES.get(observation)) is not None:
            leg.observe(observation, next_phase)
        if role:
            leg.role = str(role)
        if endpoint_id:
            leg.endpoint_id = str(endpoint_id).strip()
        if projects_account and not leg.projects_account:
            from ...core.transactions import preserve
            preserve(leg, "projects_account")
            leg.projects_account = True
        if projects_account and leg.endpoint_id:
            claim = self.endpoint_claim_receipt(session.call_id, leg.endpoint_id)
            if claim is not None and claim.current:
                claim.bind_projection(leg)
        if sip_call_id:
            leg.sip_call_id = str(sip_call_id).strip()
        if selection is not None:
            leg.selection = selection
        if offer_peer_leg_id is not None:
            leg.offer_peer_leg_id = offer_peer_leg_id
        if bind_signaling is not None:
            bind_signaling(leg)
        if media is not None:
            leg.media = media
        else:
            identity = self._media_identity(session.call_id, clean_leg_id)
            if identity in self.media_legs:
                leg.media = self.media_legs[identity]
                self._promote_leg_media(identity)
        if leg.media is not None:
            self._promote_leg_media(leg.media.identity)
        if closer is not None:
            leg.closer = closer
        if leg.driver is None and self.leg_driver_factory is not None:
            driver = self.leg_driver_factory(session, leg)
            if driver is not None:
                leg.bind_driver(driver)
        if leg.driver is not None and leg.media is not None and leg.driver.current():
            stream_kinds: tuple[Literal["audio", "video"], ...] = ("audio", "video")
            for stream_kind in stream_kinds:
                if (stream := getattr(leg.media, stream_kind)) is not None:
                    leg.driver.bind_media(stream_kind, stream)
        session.revision += 1
        if cause is not None:
            from .activity import CallActivityKind
            session.record_activity(CallActivityKind.PARTICIPANT_RELEASED,
                endpoint_id=leg.endpoint_id, cause=cause, termination_intent=termination_intent)
        session.state_changed()
        return True

    def task_for(self, call_id: str, name: str) -> asyncio.Task[object] | None:
        """Return one task owned by the current call generation."""

        session = self.get_session(call_id)
        return session.named_tasks.get(name) if session is not None else None

    def cancel_task(self, call_id: str, name: str) -> asyncio.Task[object] | None:
        """Cancel and detach one named task from the current generation."""

        session = self.get_session(call_id)
        if session is None:
            return None
        task = session.named_tasks.get(name)
        if task is None:
            return None
        session.release_task(task)
        if not task.done():
            task.cancel()
        return task

    def set_bridge_link(self, source_call_id: str, dest_call_id: str) -> None:
        """Attach one destination dialog identity to its source session."""

        session = self.get_session(source_call_id)
        clean_dest_call_id = str(dest_call_id or "").strip()
        if session is None or not session.live or not clean_dest_call_id:
            raise RuntimeError(f"call session {source_call_id!r} is unavailable")
        session.relate_calls(bridge_dest_call_id=clean_dest_call_id)

    def forget_bridge_link(self, source_call_id: str) -> str:
        """Remove and return one destination link without ending the session."""

        session = self.get_session(source_call_id)
        if session is None or session.phase is SessionPhase.TERMINATED:
            return ""
        dest_call_id = session.relations.bridge_dest_call_id
        session._relations = replace(session.relations, bridge_dest_call_id="")
        return dest_call_id

    def attach_relay(self, call_id: str, relay: Any) -> None:
        """Make one RTP relay a media resource of its call session."""

        clean_call_id = str(call_id or "").strip()

        async def _stop_relay(_reason: str) -> None:
            await relay.stop()

        if not self.own_resource(
            clean_call_id,
            f"relay:{clean_call_id}",
            relay,
            _stop_relay,
            stage=CleanupStage.MEDIA,
        ):
            raise RuntimeError(f"call session {call_id!r} is unavailable")

        descriptor = self.resource_for(clean_call_id, "preanswered")
        if (isinstance(descriptor, dict)
                and (previous := descriptor.get("application_connection")) is not None
                and previous is not relay):
            from ...core.transactions import after_commit
            from ...core.utilities.media_reservation import release_media_reservation

            # The new connection owns the permanent legs. Remove the old
            # application's projection in the same journal as its replacement.
            self.release_resource(clean_call_id, f"preanswered:{clean_call_id}", value=descriptor)
            after_commit(lambda: release_media_reservation(descriptor))

    def get_leg_media(self, call_id: str, leg_id: str) -> MediaLeg | None:
        """Read the exact permanent media owner of a current or prepared Leg."""
        session_id = self.resolve_session_id(call_id)
        session = self.get_session(session_id)
        leg = session.legs.get(leg_id) if session is not None else None
        if leg is not None and leg.media is not None:
            return leg.media
        return self.media_legs.get(self._media_identity(session_id, leg_id))

    def release_empty_leg_media(
        self, call_id: str, leg_id: str, expected_owner: MediaLeg
    ) -> bool:
        """Retire a rolled-back preparation before its asynchronous drain.

        A later preparation may reuse the leg ID, but must receive a different
        permanent media owner. Removing the exact empty owner synchronously
        prevents its delayed close from acquiring that later preparation.
        """
        identity = self._media_identity(str(call_id), str(leg_id))
        if self.media_legs.get(identity) is not expected_owner:
            return False
        if expected_owner.audio is not None or expected_owner.video is not None:
            raise RuntimeError("An attached media stream cannot be released as empty")
        if any(leg.media is expected_owner for session in self.sessions.values()
               for leg in session.legs.values()):
            raise RuntimeError("A live participation still owns this media")
        self.media_legs.pop(identity)
        pending = self._pending_media_legs.pop(identity, None)
        if pending is not None:
            session, name = pending
            session.release_resource(name, value=expected_owner)
        return True

    def restore_retired_leg_media(self, session: CallSession, leg: CallLeg) -> bool:
        """Restore discovery for an explicitly restored, still-live owner."""
        from ...core.transactions import on_rollback
        media = leg.media
        if media is None:
            return False
        if not session.live or session.legs.get(leg.leg_id) is not leg or media.closed:
            raise RuntimeError("The restored participation no longer owns live media")
        previous = self.media_legs.get(media.identity)
        if previous is media:
            return True
        if previous is not None:
            raise RuntimeError("A successor already owns the restored media identity")

        def remove() -> None:
            if self.media_legs.get(media.identity) is media:
                self.media_legs.pop(media.identity)

        on_rollback(remove)
        self.media_legs[media.identity] = media
        return True

    @committed_operation
    def attach_leg_media(
        self, call_id: str, leg_id: str, kind: Literal["audio", "video"], stream: MediaStreamOwner
    ) -> MediaLeg:
        """Attach transport ownership to the exact signaling leg.

        Preparation can precede publication of the CallLeg. Its temporary
        cleanup is promoted, once, when observe_leg installs that same leg.
        """
        from ...core.transactions import on_rollback

        session = self.get_session(self.resolve_session_id(call_id))
        if session is None or not session.live:
            raise RuntimeError("The call ended before media preparation")
        clean_leg_id = str(leg_id or "").strip()
        if not clean_leg_id:
            raise ValueError("A media owner requires its exact signaling leg")
        if kind not in {"audio", "video"}:
            raise RuntimeError("The media leg cannot acquire this stream")
        identity = self._media_identity(session.call_id, clean_leg_id)
        leg = session.legs.get(clean_leg_id)
        if leg is not None and leg.phase in {LegPhase.CLOSING, LegPhase.CLOSED}:
            raise RuntimeError("The closing participant cannot acquire media")
        previous_index = self.media_legs.get(identity)
        previous_pending = self._pending_media_legs.get(identity)
        previous_leg_media = leg.media if leg is not None else None
        media = leg.media if leg is not None else None
        if media is not None and media.closed:
            raise RuntimeError("The participant's permanent media has ended")
        if media is None:
            media = self.media_legs.get(identity)
        if media is None or media.closed:
            def forget(value: MediaLeg) -> None:
                # The permanent owner can move to another call. Retirement
                # follows its current index, and never removes a successor
                # merely because it reused the earlier media identity.
                current_identity = value.identity
                if self.media_legs.get(current_identity) is value:
                    self.media_legs.pop(current_identity, None)
                    self._pending_media_legs.pop(current_identity, None)
            media = MediaLeg(identity, on_close=forget)
        previous_stream = media.audio if kind == "audio" else media.video
        pending_resource = None

        def restore_attachment() -> None:
            # The preparer still owns any newly allocated stream after a
            # failed publication. Restore ownership synchronously; it drains
            # its captured allocation without touching a later participant.
            if not session.live:
                return
            if kind == "audio" and media.audio is stream:
                media.audio = previous_stream
            elif kind == "video" and media.video is stream:
                media.video = previous_stream
            if leg is not None and leg.media is media:
                leg.media = previous_leg_media
            if pending_resource is not None:
                session.resources[:] = [item for item in session.resources if item is not pending_resource]
            if self.media_legs.get(identity) is media:
                if previous_index is None:
                    self.media_legs.pop(identity, None)
                else:
                    self.media_legs[identity] = previous_index
            pending = self._pending_media_legs.get(identity)
            if pending is None or pending == (session, f"media_leg:{identity}"):
                if previous_pending is None:
                    self._pending_media_legs.pop(identity, None)
                else:
                    self._pending_media_legs[identity] = previous_pending

        on_rollback(restore_attachment)
        self.media_legs[identity] = media
        media.attach_stream(kind, stream)
        if leg is not None:
            if leg.media is not None and leg.media is not media:
                raise RuntimeError("The signaling leg already owns different media")
            leg.media = media
            if leg.driver is not None:
                leg.driver.bind_media(kind, stream)
            self._promote_leg_media(media.identity)
        elif identity not in self._pending_media_legs:
            name = f"media_leg:{identity}"
            pending_resource = session.add_resource(name, media, media.close, stage=CleanupStage.RESERVATION)
            self._pending_media_legs[identity] = (session, name)
        session.state_changed()
        return media

    def restore_leg_state(self, call_id: str, leg: CallLeg, previous: tuple[CallState, LegPhase, str, str] | None,
                          *, generation: int) -> bool:
        """Restore only a failed attempt's current leg, through its state owner."""
        session = self.get_session(call_id, generation=generation)
        if session is None or not session.live or session.legs.get(leg.leg_id) is not leg:
            return False
        if previous is None:
            # A newly published offer is cancelled before its leg is removed.
            # The account becomes idle after departure; that is not the
            # terminal outcome of the failed participant's attempt.
            leg.observe(CallState.CANCELLED, LegPhase.CLOSED)
        else:
            observation, phase, leg.role, leg.endpoint_id = previous
            leg.observe(observation, phase)
        session.revision += 1
        session.state_changed()
        return True

    def retire_leg(self, call_id: str, leg: CallLeg, *, endpoint_id: str, generation: int) -> bool:
        """Mark the owned old transfer participant as closing without duplication."""
        session = self.get_session(call_id, generation=generation)
        if session is None or not session.live or session.legs.get(leg.leg_id) is not leg:
            return False
        leg.observe(leg.state, LegPhase.CLOSING)
        leg.endpoint_id = endpoint_id
        session.revision += 1
        session.state_changed()
        return True

    def own_task(
        self,
        call_id: str,
        task: asyncio.Task[Any],
        *,
        name: str = "",
        generation: int | None = None,
    ) -> bool:
        """Make one background call task part of the cleanup barrier."""

        session = self.get_session(call_id, generation=generation)
        if session is None or not session.live:
            return False
        session.own_task(task, name=name)
        return True

    def release_task(
        self,
        call_id: str,
        task: asyncio.Task[Any],
        *,
        generation: int | None = None,
    ) -> bool:
        """Transfer a task to an explicit cleanup path."""

        session = self.get_session(call_id, generation=generation)
        if session is None or session.phase is SessionPhase.TERMINATED:
            return False
        return session.release_task(task)

    def artifacts_for(self, call_id: str) -> CallArtifacts | None:
        """Return transient state owned by the current call generation."""

        session = self.get_session(call_id)
        return session.artifacts if session is not None else None
