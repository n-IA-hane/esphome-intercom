# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Explicit PBX call-session ownership and cancellation-safe teardown."""

from __future__ import annotations

import asyncio
from contextlib import AbstractContextManager, contextmanager
from collections import deque
from contextvars import ContextVar
from collections.abc import Awaitable, Callable, Collection, Coroutine, Iterator
from dataclasses import dataclass, field, fields, replace
from enum import Enum, IntEnum
import inspect
import logging
import time
from types import TracebackType
from typing import Any, Literal, NamedTuple, TypeAlias, TYPE_CHECKING, TypeVar, Unpack
from weakref import ReferenceType, WeakKeyDictionary, ref

from .observations import CallState
from .causes import TerminalReason
from .termination import TerminationIntent, TerminationInitiator as TerminationInitiator, TerminationPreparation, TerminationPreparer, TerminationObserver
from .phases import SessionPhase, LegKind, LegPhase, ParticipantExitScope
from .media import AcceptedLegMedia, MediaIdentity, MediaLeg, MediaStreamOwner
from .operations import CallExecutor, CallOperation, ExecutorSnapshot, InitialRouteIdentity
from .dtmf import CallDtmfInput
from .facts import CameraSendState, CallControllers, CallMediaOwners, CallMetadata, CallParticipants, CallRelations, CallPolicyState, CallParking, PROTECTED_CALL_KEYS
from .origin import CallOrigin, CallPermissions
from ...core.task_cleanup import async_wait_for_cleanup
from ...core.task_runtime import create_deferred_task
from .task_results import CallTaskFailure, CallTaskScope
from ...core.transactions import MutationJournal, guard_rollback, on_rollback

if TYPE_CHECKING:
    from .pending_route import PendingRoute
    from .activity import CallActivity, CallActivityFacts, CallActivityKind
    from .application import ApplicationHost
    from .control import CallControl
    from .snapshots import CallStateSnapshot
    from .route_selection import DestinationSelection, RouteChoice
    from .registry import CallRegistryOperations
    from .leg_driver import LegDriver
    from .media_receipt import HoldReceipt
    from .facts import CallDocumentControllerGrant


_LOGGER = logging.getLogger(__name__)
_TASK_LINEAGE: ContextVar[tuple[tuple[ReferenceType[CallSession],
    ReferenceType[asyncio.Task[object]]], ...]] = ContextVar("voip_owned_task_lineage", default=())
class _Unchanged(Enum):
    VALUE = 0


_UNCHANGED = _Unchanged.VALUE
_T = TypeVar("_T")

AsyncCloser: TypeAlias = Callable[[str], Awaitable[None] | None]

class CleanupStage(IntEnum):
    """Teardown order; higher stages close before lower stages."""

    OBSERVER = 40
    MEDIA = 30
    LEG = 20
    RESERVATION = 10


@dataclass(frozen=True, slots=True)
class CallToken:
    call_id: str
    generation: int


async def _run_closer(closer: AsyncCloser | None, reason: str) -> None:
    if closer is None:
        return
    result = closer(reason)
    if inspect.isawaitable(result):
        await result


@dataclass(frozen=True, slots=True)
class MediaObservation:
    """One participant's accepted operation or diagnostic refusal.

    Formats, directions and active attachments remain on the media owner.
    This records only facts that cannot be reconstructed from that contract.
    """

    method: str
    video_requested: bool | None
    failure_detail: str
    revision: int
    early_dialog_tag: str = ""


@dataclass(slots=True)
class CallLeg:
    """One independently closable signaling/media leg of a call."""

    leg_id: str
    kind: LegKind
    endpoint_id: str = ""
    sip_call_id: str = ""
    phase: LegPhase = LegPhase.NEW
    dialog: Any | None = None
    media: MediaLeg | None = None
    media_ports: tuple[MediaStreamOwner, ...] = ()
    signaling: Any | None = None
    exit_scope: ParticipantExitScope = ParticipantExitScope.CALL
    role: str = ""
    _observation: CallState = field(default=CallState.NEW, repr=False)
    local_uri: str = ""
    remote_uri: str = ""
    trunk_id: str = ""
    selection: DestinationSelection | None = None
    media_observation: MediaObservation | None = None
    _accepted_media: AcceptedLegMedia | None = field(default=None, init=False, repr=False)
    _accepted_media_receipt: HoldReceipt | None = field(default=None, init=False, repr=False)
    media_client_id: str = ""
    offer_peer_leg_id: str = ""
    projects_account: bool = False
    driver: LegDriver | None = field(default=None, repr=False)
    closer: AsyncCloser | None = field(default=None, repr=False)
    _close_task: asyncio.Task[None] | None = field(default=None, init=False, repr=False)

    def __setattr__(self, name: str, value: object) -> None:
        if name == "phase" and not isinstance(value, LegPhase):
            raise TypeError("A leg phase requires LegPhase")
        if name == "kind" and not isinstance(value, LegKind):
            raise TypeError("A leg kind requires LegKind")
        if name == "exit_scope" and not isinstance(value, ParticipantExitScope):
            raise TypeError("A participant exit scope requires ParticipantExitScope")
        if name == "driver":
            previous = getattr(self, "driver", None)
            if previous is not None and value is not previous:
                raise RuntimeError("The leg already has a permanent driver")
        object.__setattr__(self, name, value)

    def __post_init__(self) -> None:
        if not isinstance(self.kind, LegKind) or not isinstance(self.phase, LegPhase):
            raise TypeError("A leg requires closed kind and phase values")
        self._observation = CallState(self._observation)

    @property
    def state(self) -> CallState:
        """Read-only protocol observation; operational decisions use phase."""
        return self._observation

    def observe(self, state: CallState | str, phase: LegPhase) -> None:
        observation = CallState(state)
        if not isinstance(phase, LegPhase):
            raise TypeError("A leg observation requires LegPhase")
        self._observation, self.phase = observation, phase
        if phase in {LegPhase.ANSWERED, LegPhase.HELD, LegPhase.CLOSING, LegPhase.CLOSED}:
            self.observe_early_media("")

    @property
    def early_dialog_tag(self) -> str:
        return self.media_observation.early_dialog_tag if self.media_observation is not None else ""

    def observe_early_media(self, tag: str) -> None:
        """Record the selected provisional contract on its permanent leg."""
        if not isinstance(tag, str):
            raise TypeError("An early dialog tag must be a string")
        previous = self.media_observation
        if previous is not None:
            self.media_observation = replace(previous, early_dialog_tag=tag)
        elif tag:
            self.media_observation = MediaObservation("INVITE", None, "", 0, tag)

    @property
    def accepted_media(self) -> AcceptedLegMedia | None:
        """Return the last media facts committed by the common media owner."""
        return self._accepted_media

    @property
    def accepted_media_receipt(self) -> HoldReceipt | None:
        """Return the exact revision identity, including equivalent renewals."""
        return self._accepted_media_receipt

    def install_accepted_media(self, receipt: HoldReceipt) -> None:
        """Compare and replace this participant's exact admitted revision."""
        from ...core.transactions import preserve

        if (receipt.leg is not self or receipt.driver is not self.driver
                or receipt.previous is not self._accepted_media_receipt):
            raise RuntimeError("The accepted media revision belongs to another owner")
        preserve(self, "_accepted_media", "_accepted_media_receipt")
        self._accepted_media = receipt.accepted
        self._accepted_media_receipt = receipt

    def media_port[Port: MediaStreamOwner](self, port_type: type[Port]) -> Port | None:
        """Return the port of this driver's requested type on this participation."""
        for port in self.media_ports:
            if isinstance(port, port_type):
                return port
        return None

    def replace_media_port(self, previous: MediaStreamOwner | None, port: MediaStreamOwner | None) -> None:
        """Replace an exact owned port, preserving its binding across rollback."""
        from ...core.transactions import preserve

        if self.phase in {LegPhase.CLOSING, LegPhase.CLOSED}:
            raise RuntimeError("The closing participant cannot change media ports")
        if previous is port:
            return
        if previous is not None and not any(existing is previous for existing in self.media_ports):
            raise RuntimeError("The previous media port is no longer owned")
        retained = tuple(existing for existing in self.media_ports if existing is not previous)
        if port is not None:
            if any(existing is port for existing in retained):
                raise RuntimeError("The media port is already owned")
            retained += (port,)
        preserve(self, "media_ports")
        self.media_ports = retained

    def has_driver(self, candidate: object) -> bool:
        """Compare an offered or previously revoked driver with this exact binding."""
        return self.driver is candidate

    def bind_driver(self, driver: LegDriver) -> LegDriver:
        """Associate one permanent signaling/transport driver with this leg."""
        if driver is None:
            raise TypeError("A leg driver cannot be empty")
        if self.driver is not None and self.driver is not driver:
            raise RuntimeError("The leg already has a permanent driver")
        self.driver = driver
        return driver

    @property
    def closed(self) -> bool:
        return self.phase is LegPhase.CLOSED

    async def close(self, reason: str, *, before_signaling: AsyncCloser | None = None) -> None:
        """Quiesce and close once, including a captured external signal closer.

        Some protocol participants have a session-owned signal endpoint rather
        than a leg-local closer. Its final exchange belongs inside this same
        closing lifetime, before sockets can be released or reused.
        """

        if self._close_task is None:
            self.phase = LegPhase.CLOSING
            self.observe_early_media("")
            media = self.media
            streams = (media.audio, media.video) if media is not None else ()
            ports = tuple(port for port in self.media_ports if all(port is not stream for stream in streams))
            closer = self.closer

            async def _close() -> None:
                failures: list[BaseException] = []
                try:
                    for transport in ((media, *ports) if media is not None else ports):
                        try:
                            transport.quiesce()
                        except BaseException as error:
                            failures.append(error)
                    for signal in (before_signaling, closer):
                        try:
                            await _run_closer(signal, reason)
                        except BaseException as error:
                            failures.append(error)
                    # Hold the physical owners until both signaling hooks have settled.
                    if media is not None:
                        try:
                            await media.close(reason)
                        except BaseException as error:
                            failures.append(error)
                    for port in ports:
                        try:
                            await port.close()
                        except BaseException as error:
                            failures.append(error)
                finally:
                    self.phase = LegPhase.CLOSED
                if len(failures) == 1:
                    raise failures[0]
                if failures:
                    raise BaseExceptionGroup("Participant cleanup failed", failures)

            self._close_task = asyncio.create_task(
                _close(),
                name=f"voip-call-leg-close-{self.leg_id}",
            )
        await async_wait_for_cleanup(self._close_task)


@dataclass(slots=True)
class ManagedResource:
    """One non-leg resource owned by a call session."""

    name: str
    value: Any
    closer: AsyncCloser | None
    stage: CleanupStage = CleanupStage.RESERVATION
    _close_task: asyncio.Task[None] | None = field(default=None, init=False, repr=False)

    async def close(self, reason: str) -> None:
        if self._close_task is None:
            self._close_task = asyncio.create_task(
                _run_closer(self.closer, reason),
                name=f"voip-call-resource-close-{self.name}",
            )
        await async_wait_for_cleanup(self._close_task)


@dataclass(frozen=True, slots=True)
class SessionTerminationResult:
    reason: str
    closed_legs: tuple[str, ...]
    closed_resources: tuple[str, ...]
    errors: tuple[str, ...]


@dataclass(slots=True)
class CallEventContext:
    """Bounded automation history owned by one call generation."""

    sequence: int = 0
    state: str = ""
    previous_state: str = ""
    route_history: list[dict[str, Any]] = field(default_factory=list)
    route_hops: int = field(default=0, kw_only=True)
    connected_at: float = 0.0
    duration_seconds: int | None = None
    terminal_summary_claimed: bool = False
    terminal_endpoint_ids: frozenset[str] = field(default_factory=frozenset)
    terminal_participants: CallParticipants = field(default_factory=CallParticipants)
    terminal_origin: CallOrigin = field(default_factory=CallOrigin)
    terminal_outbound_trunk_id: str = ""
    terminal_absorbed_into_call_id: str = ""
    terminal_absorbed_call_ids: tuple[str, ...] = ()
    terminal_presentation: dict[str, Any] = field(default_factory=dict)
    # Controller identity and whether the connected peer ended this generation.
    terminal_automation: tuple[str, bool] | None = field(default=None, kw_only=True, repr=False)
    trigger_sequences: WeakKeyDictionary[object, dict[str, tuple[int, str]]] | None = field(default=None, repr=False)
    connected_at_epoch: float = 0.0
    terminal_revision: int = field(default=0, kw_only=True)

    def stop_timing(self) -> None:
        """End conversation time at hangup, before SIP teardown can block."""
        if self.connected_at and self.duration_seconds is None:
            self.duration_seconds = max(0, round(time.monotonic() - self.connected_at))

    def accept_trigger(self, subscriber: object, sequence: int, destination: str, *, namespace: str = "") -> bool:
        """Publish a call transition once per native subscription and destination."""
        if self.trigger_sequences is None:
            self.trigger_sequences = WeakKeyDictionary()
        sequences = self.trigger_sequences.setdefault(subscriber, {})
        previous = sequences.get(namespace)
        if previous is not None and (sequence < previous[0] or previous == (sequence, destination)):
            return False
        sequences[namespace] = (sequence, destination)
        return True


@dataclass(slots=True)
class CallArtifacts:
    """Transient coordination state owned by one call generation."""

    pending_invite: Any | None = None
    caller_invite: Any | None = None
    pending_route: PendingRoute | None = None
    route_token: CallOperation | InitialRouteIdentity = field(
        default_factory=InitialRouteIdentity, repr=False
    )
    video_parameter_sets: tuple[bytes, ...] | None = None
    forward_claim: CallOperation | None = None
    answer_commit: bool = False
    trunk_closed: bool = False
    delayed_offer_ports: Any | None = None
    routing_decisions: dict[tuple[str, str], RouteChoice] = field(default_factory=dict)
    dial_attempt: Any | None = None
    # Keep the last admitted identity after its physical owner closes. An old
    # receipt cannot regain authority when a successor also finishes quickly.
    dial_operation: CallOperation | None = None

    def settle(self, intent: TerminationIntent | None = None) -> None:
        """Make every pending coordination artifact terminal exactly once."""

        route = self.pending_route
        if route is not None:
            route.settle(intent)
        self.pending_invite = None
        self.caller_invite = None
        self.pending_route = None
        self.routing_decisions.clear()
        self.dial_attempt = None
        self.dial_operation = None
        self.video_parameter_sets = None
        self.forward_claim = None
        self.answer_commit = False
        self.trunk_closed = True
        delayed_offer_ports = self.delayed_offer_ports
        self.delayed_offer_ports = None
        if delayed_offer_ports is not None:
            delayed_offer_ports.release()


class CallSession:
    """Authoritative owner of one PBX call and all of its resources.

    A session generation is immutable.  Async dial, media and UI callbacks
    must present the current generation before mutating it, which turns late
    completions into harmless stale observations.  Termination first closes
    new mutation, then drains resources in ``CleanupStage`` order exactly once.
    """

    def __init__(
        self,
        call_id: str,
        generation: int,
        *,
        phase: SessionPhase = SessionPhase.NEW,
        observation_only: bool = False,
        termination_preparer: TerminationPreparer | None = None,
        termination_observer: TerminationObserver | None = None,
        on_terminated: Callable[['CallSession', SessionTerminationResult], None]
        | None = None,
        state_runtime: 'CallRegistryOperations | None' = None,
    ) -> None:
        clean_call_id = str(call_id or "").strip()
        if not clean_call_id:
            raise ValueError("call_id must not be empty")
        if int(generation) <= 0:
            raise ValueError("generation must be positive")
        if not isinstance(phase, SessionPhase):
            raise TypeError("A call phase requires SessionPhase")
        self._call_id = clean_call_id
        self._absorbed_into_call_id = ""
        self._absorbed_call_ids: tuple[str, ...] = ()
        self.retired_signaling_ids: frozenset[str] = frozenset()
        self.state_runtime = state_runtime
        self._generation = int(generation)
        self.revision = 0
        self._state = CallState(phase.value)
        self._observation_only = bool(observation_only)
        from .control import CallControl
        self._control = CallControl(self)
        self.executor = CallExecutor(self)
        self.dtmf_input = CallDtmfInput(self)
        self.outcome = ""
        self.caller = ""
        # Never put untrusted image hints in public metadata or activity history.
        self.caller_icon_uri: str | None = None
        self.caller_icon_endpoint_id = ""
        self.caller_photo_withheld = False
        self.icon_revision = 0
        self.callee = ""
        self.route_kind = ""
        self.phase = phase
        self._termination_intent: TerminationIntent | None = None
        # Freeze the admitted participants before reservation cleanup empties
        # the live claims. Historical legs are not recipients of a later BYE.
        self.termination_participants: frozenset[str] | None = None
        self.answer_committed = False
        self.legs: dict[str, CallLeg] = {}
        self.resources: list[ManagedResource] = []
        self.tasks: set[asyncio.Task[object]] = set()
        self.cleanup_tasks: set[asyncio.Task[object]] = set()
        self.named_tasks: dict[str, asyncio.Task[object]] = {}
        self._task_failure_count = 0
        self._task_failures: deque[CallTaskFailure] = deque(maxlen=32)
        self.video_intent_lock = asyncio.Lock()
        self.camera_send_authorizations: dict[str, CameraSendState] = {}
        self.endpoint_claims: dict[str, str] = {}
        self.event_context = CallEventContext()
        # Operation occurrences are committed with the same transaction as
        # ownership. They contain no view state or adapter payload.
        self.call_activities: tuple[CallActivity, ...] = ()
        self._pending_activities: tuple[CallActivity, ...] = ()
        self.committed_state: CallStateSnapshot | None = None
        self._state_observer: Callable[[CallSession], None] | None = None
        self._state_notification_depth = 0
        self._state_notification_pending = False
        self.artifacts = CallArtifacts()
        self._metadata: dict[str, Any] = {}
        self._routing_origin = CallOrigin()
        self._routing_permissions = CallPermissions()
        self._participants = CallParticipants()
        self._relations = CallRelations()
        self._controllers = CallControllers()
        self._media_owners = CallMediaOwners()
        self._policy = CallPolicyState()
        self._parking: CallParking | None = None
        self._metadata_view = CallMetadata(self)
        self.termination_started = asyncio.Event()
        self.terminated = asyncio.Event()
        self._termination_task: asyncio.Task[SessionTerminationResult] | None = None
        self._termination_initiator: asyncio.Task[object] | None = None
        self._termination_preparer = termination_preparer
        self._termination_preparation: TerminationPreparation | None = None
        self._termination_preparation_errors: tuple[str, ...] = ()
        self._termination_observer = termination_observer
        self._on_terminated = on_terminated

    @property
    def control(self) -> CallControl:
        """The current operation owner; its identity fences stale commands."""
        return self._control

    def install_application_control(self, application: ApplicationHost) -> None:
        """Revoke the preceding operation owner at the application's cutover."""
        from .control import CallControl
        self.ensure_live()
        if application.session is not self:
            raise RuntimeError("The application belongs to another call")
        if self._control.application is not application:
            successor = CallControl(self, self._control.name)
            successor.application = application
            self._control = successor

    def install_conversation_control(self, owner: str = "bridge") -> None:
        """Publish the authority of a newly committed conversation.

        The previous application can remain a fallback during preparation.
        Once the topology commits, its asynchronous completion must no longer
        control either participant or terminate their successor conversation.
        SessionHandoff restores the exact former control if publication fails.
        """
        from .control import CallControl
        self.ensure_live()
        self._control = CallControl(self, owner)

    def restore_control(self, control: CallControl) -> None:
        """Restore an explicitly retained authority after a failed route."""
        self.ensure_live()
        if control.session is not self:
            raise RuntimeError("The retained control belongs to another call")
        self._control = control

    @property
    def owner(self) -> str:
        """Compatibility label for diagnostics and serialized snapshots."""
        return self._control.name

    def describe_owner(self, value: str) -> None:
        """Change a diagnostic label without granting or revoking authority."""
        if not isinstance(value, str):
            raise TypeError("An owner description must be a string")
        self._control.name = value

    @property
    def terminal_reason(self) -> TerminalReason | Literal[""]:
        """A terminal cause can only come from the admitted terminal intent."""
        return self.termination_intent.reason if self.termination_intent is not None else ""

    @property
    def termination_intent(self) -> TerminationIntent | None:
        return self._termination_intent

    @property
    def termination_preparation(self) -> TerminationPreparation | None:
        """The admitted adapter work, exposed read-only for adapter diagnostics."""
        return self._termination_preparation

    @property
    def phase(self) -> SessionPhase:
        return self._phase

    @phase.setter
    def phase(self, value: SessionPhase) -> None:
        if not isinstance(value, SessionPhase):
            raise TypeError("A call phase requires SessionPhase")
        self._phase = value

    def mutation_transaction(self, *others: CallSession) -> SessionHandoff:
        """Stage ownership changes with rollback over the exact participating Calls."""
        return SessionHandoff(self.state_runtime, self, *others)

    @property
    def call_id(self) -> str:
        """Immutable public identity, independent of the current SIP dialogs."""
        return self._call_id

    @property
    def generation(self) -> int:
        return self._generation

    def icon_changed(self) -> None:
        """Refresh presentation without publishing the URI or changing call preconditions."""
        self.icon_revision += 1
        self.state_changed()

    @property
    def metadata(self) -> CallMetadata:
        """Read-only boundary projection; application values use explicit APIs."""
        return self._metadata_view

    @property
    def observation_only(self) -> bool:
        return self._observation_only

    def materialize(self) -> None:
        """Admit an owned call once; a later observation cannot dematerialise it."""
        self.ensure_live()
        self._observation_only = False

    @property
    def id(self) -> str:
        return self.call_id

    @property
    def absorbed_into_call_id(self) -> str:
        return self._absorbed_into_call_id

    @property
    def absorbed_call_ids(self) -> tuple[str, ...]:
        return self._absorbed_call_ids

    def absorb_consultation(self, consultation: 'CallSession') -> None:
        """Correlate an absorbed call without making its ID a control alias.

        The topology owner calls this inside the same SessionHandoff that
        reparents the surviving legs. Cleanup of the consultation still belongs
        to that session, and a failed handoff restores both correlations.
        """
        self.ensure_live()
        consultation.ensure_live()
        if (consultation is self or self.absorbed_into_call_id
                or consultation.absorbed_into_call_id):
            raise ValueError("a call can be absorbed only once into a retained conversation")
        self._absorbed_call_ids = tuple(dict.fromkeys((
            *self._absorbed_call_ids, consultation.call_id,
            *consultation.absorbed_call_ids,
        )))
        consultation._absorbed_into_call_id = self.call_id
        self.state_changed()
        consultation.state_changed()

    @property
    def state(self) -> CallState:
        """Return the public projection of the authoritative phase."""

        return self._state

    def apply_observation(
        self,
        state: str,
        phase: SessionPhase | None,
    ) -> bool:
        """Apply one public state and accepted phase as one mutation."""

        state = CallState(state)
        if phase is not None and not isinstance(phase, SessionPhase):
            raise TypeError("An observed phase requires SessionPhase")
        changed = self._state != state or (
            phase is not None and self.phase is not phase
        )
        self._state = state
        if phase is not None:
            self.phase = phase
        return changed

    @property
    def token(self) -> CallToken:
        return CallToken(self.call_id, self.generation)

    @property
    def live(self) -> bool:
        return self.phase not in {SessionPhase.TERMINATING, SessionPhase.TERMINATED}

    def owns(self, token: CallToken) -> bool:
        return bool(
            self.live
            and token.call_id == self.call_id
            and token.generation == self.generation
        )

    def claim_answer(self, token: CallToken, claim: Callable[[], bool]) -> bool:
        """Commit one successful answer transition for this generation."""

        if not self.owns(token) or self.answer_committed:
            return False
        if not bool(claim()) or not self.owns(token):
            return False
        self.answer_committed = True
        return True

    def ensure_live(self, token: CallToken | None = None) -> None:
        if not self.live or (token is not None and not self.owns(token)):
            raise RuntimeError(f"call session {self.call_id!r} is no longer current")

    def ensure_transferable(self) -> None:
        """Allow terminal adapters to detach resources before cleanup starts."""

        if self.phase is SessionPhase.TERMINATED or self._termination_task is not None:
            raise RuntimeError(f"call session {self.call_id!r} cleanup has started")

    def update_metadata(self, **values: Any) -> None:
        """Update application/presentation values, never authoritative facts."""

        self.ensure_live()
        protected = PROTECTED_CALL_KEYS.intersection(values)
        if protected:
            raise TypeError("Call facts require their owner API: " + ", ".join(sorted(protected)))
        self._metadata.update(values)
        self.state_changed()

    @property
    def participants(self) -> CallParticipants:
        return self._participants

    def update_participants(
        self, *, endpoint_id: str | None = None, source_endpoint_id: str | None = None,
        dest_endpoint_id: str | None = None, target_endpoint_id: str | None = None,
        ring_endpoint_ids: Collection[str] | None = None,
    ) -> None:
        """Replace selected routing roles without changing permanent Leg ownership."""
        self.ensure_live()
        previous = self._participants
        if isinstance(ring_endpoint_ids, str):
            raise TypeError("Ringing participants must be an identity collection")
        self._participants = CallParticipants(
            endpoint_id=previous.endpoint_id if endpoint_id is None else endpoint_id,
            source_endpoint_id=previous.source_endpoint_id if source_endpoint_id is None else source_endpoint_id,
            dest_endpoint_id=previous.dest_endpoint_id if dest_endpoint_id is None else dest_endpoint_id,
            target_endpoint_id=previous.target_endpoint_id if target_endpoint_id is None else target_endpoint_id,
            ring_endpoint_ids=previous.ring_endpoint_ids if ring_endpoint_ids is None else tuple(ring_endpoint_ids),
        )
        self._routing_permissions = replace(self._routing_permissions,
            endpoint_ids=tuple(dict.fromkeys((*self._routing_permissions.endpoint_ids,
                *filter(None, (self._participants.source_endpoint_id,
                               self._participants.dest_endpoint_id,
                               self._participants.endpoint_id))))),
        )
        self.state_changed()

    @property
    def relations(self) -> CallRelations:
        return self._relations

    def relate_calls(
        self, *, source_call_id: str | None = None, bridge_dest_call_id: str | None = None
    ) -> None:
        """Record the exact related signaling identities for boundary projection."""
        self.ensure_live()
        values = {key: value for key, value in (
            ("source_call_id", source_call_id), ("bridge_dest_call_id", bridge_dest_call_id),
        ) if value is not None}
        if any(not isinstance(value, str) for value in values.values()):
            raise TypeError("Call relationships require call identities")
        self._relations = replace(self._relations, **values)
        self.state_changed()

    @property
    def controllers(self) -> CallControllers:
        return self._controllers

    def set_controllers(self, value: CallControllers) -> None:
        self.ensure_live()
        if not isinstance(value, CallControllers):
            raise TypeError("Controller ownership requires CallControllers")
        self._controllers = value
        self.state_changed()

    def move_participation_grants_to(
        self, target: CallSession, leg: CallLeg
    ) -> CallDocumentControllerGrant | None:
        """Move only the grant of an exact participant already admitted to target.

        The topology transaction owns both sessions. Account-wide command
        controllers and other documents remain in their own scopes; moving a
        media grant never promotes its user to the controller of another call.
        """
        self.ensure_live()
        target.ensure_live()
        if (target is self or target.state_runtime is not self.state_runtime
                or target.legs.get(leg.leg_id) is not leg or self.legs.get(leg.leg_id) is leg):
            raise RuntimeError("The participation was not transferred between these calls")
        grant = self.controllers.document_grant_for(leg.leg_id)
        if grant is None:
            return None
        if grant.leg is not leg or grant.document_id != leg.media_client_id:
            raise RuntimeError("The captured document grant does not own this participation")
        if target.controllers.document_grant_for(leg.leg_id) is not None:
            raise RuntimeError("The target already owns a document grant for this participation")
        with SessionHandoff(self.state_runtime, self, target):
            self.set_controllers(replace(self.controllers, document_grants=tuple(
                candidate for candidate in self.controllers.document_grants if candidate is not grant)))
            target.set_controllers(replace(target.controllers,
                document_grants=(*target.controllers.document_grants, grant)))
        return grant

    def media_owner_for(self, endpoint_id: str) -> str:
        return self._media_owners.for_endpoint(endpoint_id)

    @property
    def early_media_active(self) -> bool:
        """A selected provisional attachment exists on a still-ringing leg."""
        return self.live and any(leg.early_dialog_tag and leg.phase in {
            LegPhase.NEW, LegPhase.INVITING, LegPhase.RINGING,
        } for leg in self.legs.values())

    @property
    def policy(self) -> CallPolicyState:
        return self._policy

    def configure_policy(
        self, *, ringing_timeout: float | None | _Unchanged = _UNCHANGED,
        application_ringing_owned: bool | _Unchanged = _UNCHANGED,
        ringing_target: tuple[str, str] | None | _Unchanged = _UNCHANGED,
        failure_routes: tuple[tuple[str, str, str], ...] | _Unchanged = _UNCHANGED,
        outbound_trunk_id: str | _Unchanged = _UNCHANGED,
        hide_direct_number: bool | _Unchanged = _UNCHANGED,
    ) -> None:
        """Replace explicit plan decisions while retaining all omitted policy facts."""
        self.ensure_live()
        previous = self._policy
        self._policy = CallPolicyState(
            ringing_timeout=previous.ringing_timeout if isinstance(ringing_timeout, _Unchanged) else ringing_timeout,
            application_ringing_owned=(previous.application_ringing_owned if isinstance(application_ringing_owned, _Unchanged)
                                       else application_ringing_owned),
            ringing_target=previous.ringing_target if isinstance(ringing_target, _Unchanged) else ringing_target,
            failure_routes=previous.failure_routes if isinstance(failure_routes, _Unchanged) else failure_routes,
            outbound_trunk_id=previous.outbound_trunk_id if isinstance(outbound_trunk_id, _Unchanged) else outbound_trunk_id,
            hide_direct_number=previous.hide_direct_number if isinstance(hide_direct_number, _Unchanged) else hide_direct_number,
        )
        self.state_changed()

    def bind_media_owner(self, endpoint_id: str, document_id: str) -> None:
        self.ensure_live()
        if not isinstance(endpoint_id, str) or not isinstance(document_id, str):
            raise TypeError("Media ownership requires endpoint and document identities")
        if not endpoint_id or endpoint_id not in (
            self.participants.endpoint_ids | self.endpoint_claims.keys()
            | {leg.endpoint_id for leg in self.legs.values()}
        ):
            raise ValueError("The media endpoint is not a participant of this call")
        owners = dict(self._media_owners.documents)
        if document_id:
            owners[endpoint_id] = document_id
        else:
            owners.pop(endpoint_id, None)
        self._media_owners = CallMediaOwners(tuple(sorted(owners.items())))
        self.revision += 1
        self.state_changed()

    def record_activity(
        self, kind: CallActivityKind, **facts: Unpack[CallActivityFacts]
    ) -> None:
        """Record an accepted operation; the committed-state observer renders it."""
        self.journal_activity(kind, **facts)
        self.state_changed()

    def journal_activity(
        self, kind: CallActivityKind, **facts: Unpack[CallActivityFacts]
    ) -> None:
        """Keep an occurrence in order without announcing a state of its own."""
        from .activity import CallActivity

        self.ensure_live()
        from ...core.transactions import preserve

        preserve(self, "call_activities", "_pending_activities")
        activity = CallActivity(self.call_activities[-1].sequence + 1
                                if self.call_activities else 1, kind, **facts)
        # A view retains only a small recent tail. Every occurrence in the
        # synchronous mutation still belongs to the exact committed record.
        self.call_activities = (*self.call_activities[-63:], activity)
        self._pending_activities = (*self._pending_activities, activity)

    @property
    def outbound_line(self) -> str:
        """Expose the dialed trunk, keeping the account preference private."""
        # A losing external candidate can still be closing while the
        # connected internal participant is already answering the caller.
        destination = self.relations.bridge_dest_call_id
        if destination and (peer := self.legs.get(destination)) is not None:
            return peer.trunk_id if peer.kind is LegKind.TRUNK and peer.role == "callee" else ""
        for leg in self.legs.values():
            if (leg.kind is LegKind.TRUNK and leg.role == "callee" and leg.trunk_id
                    and (not self.live or leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED})):
                return leg.trunk_id
        # The initial trunk decision precedes creation of the outbound leg.
        return self.policy.outbound_trunk_id if self.route_kind == "trunk" else ""

    @property
    def routing_origin(self) -> CallOrigin:
        return self._routing_origin

    @property
    def routing_permissions(self) -> CallPermissions:
        return self._routing_permissions

    def set_routing(
        self, *, origin: CallOrigin | None = None, permissions: CallPermissions | None = None
    ) -> None:
        self.ensure_live()
        if origin is not None and not isinstance(origin, CallOrigin):
            raise TypeError("Routing origin requires CallOrigin")
        if permissions is not None and not isinstance(permissions, CallPermissions):
            raise TypeError("Routing permissions require CallPermissions")
        if origin is not None:
            self._routing_origin = origin
        self._routing_permissions = (permissions or self._routing_permissions).retain_limits(
            self._routing_permissions, self._routing_origin)
        self.state_changed()

    def inherit_routing(self, source: CallSession, *participants: CallSession) -> None:
        """Retain source origin and participant restrictions, never media/control data."""
        self.set_routing(origin=source.routing_origin,
            permissions=CallPermissions.inherit(self, source, *participants))

    def state_changed(self) -> None:
        """Notify the existing runtime after an owner mutation, never from a UI."""
        if self._state_notification_depth:
            self._state_notification_pending = True
        elif self._state_observer is not None:
            self._state_observer(self)

    @property
    def parking(self) -> CallParking | None:
        """Read the immutable observation committed by the parking owner."""
        return self._parking

    def replace_parking(
        self, expected: CallParking | None, value: CallParking | None
    ) -> bool:
        """Replace only the captured fact; terminal cleanup may clear its own."""
        if value is not None:
            if not isinstance(value, CallParking):
                raise TypeError("Parking observations require CallParking")
            self.ensure_live()
        if self._parking is not expected:
            return False
        from ...core.transactions import preserve

        preserve(self, "_parking", "revision")
        self._parking = value
        self.revision += 1
        self.state_changed()
        return True

    @contextmanager
    def defer_state_notifications(self) -> Iterator[None]:
        """Keep answer/resource commit failures out of successful projections."""
        self._state_notification_depth += 1
        try:
            yield
        finally:
            self._state_notification_depth -= 1
            if not self._state_notification_depth and self._state_notification_pending:
                self._state_notification_pending = False
                self.state_changed()

    def add_leg(self, leg: CallLeg) -> CallLeg:
        self.ensure_live()
        if not leg.leg_id or leg.leg_id in self.legs:
            raise ValueError(f"duplicate or empty leg_id {leg.leg_id!r}")
        self.legs[leg.leg_id] = leg
        if leg.driver is not None:
            leg.driver.reparent(self)
        self.state_changed()
        return leg

    def set_leg_exit_scope(self, leg: CallLeg, scope: ParticipantExitScope) -> None:
        """Set exit policy only on an exact, currently admitted participant."""
        self.ensure_live()
        if self.legs.get(leg.leg_id) is not leg or leg.phase in {LegPhase.CLOSING, LegPhase.CLOSED}:
            raise RuntimeError("The participant is no longer admitted to this call")
        leg.exit_scope = scope
        self.state_changed()

    def add_resource(
        self,
        name: str,
        value: Any,
        closer: AsyncCloser | None,
        *,
        stage: CleanupStage = CleanupStage.RESERVATION,
    ) -> ManagedResource:
        self.ensure_live()
        if not str(name or "").strip():
            raise ValueError("resource name must not be empty")
        if any(resource.name == str(name) for resource in self.resources):
            raise ValueError(f"duplicate resource name {name!r}")
        resource = ManagedResource(str(name), value, closer, stage)
        self.resources.append(resource)
        self.state_changed()
        return resource

    def release_resource(
        self,
        name: str,
        *,
        value: Any | None = None,
    ) -> ManagedResource | None:
        """Transfer a live resource away without closing it."""

        self.ensure_transferable()
        for index, resource in enumerate(self.resources):
            if resource.name == name and (value is None or resource.value is value):
                released = self.resources.pop(index)
                self.state_changed()
                return released
        return None

    def release_leg(
        self,
        leg_id: str,
        *,
        expected: CallLeg | None = None,
    ) -> CallLeg | None:
        """Transfer the exact captured membership to an explicit cleanup owner."""

        self.ensure_transferable()
        leg = self.legs.get(str(leg_id or "").strip())
        if leg is None or (expected is not None and leg is not expected):
            return None
        released = self.legs.pop(leg.leg_id)
        self.state_changed()
        return released

    def _check_task_admission(self, name: str, task: asyncio.Task[object] | None = None) -> str:
        self.ensure_live()
        clean_name = str(name or "").strip()
        current = self.named_tasks.get(clean_name) if clean_name else None
        if current is not None and current is not task and not current.done():
            raise ValueError(f"duplicate task name {clean_name!r}")
        return clean_name

    def own_task(
        self,
        task: asyncio.Task[_T],
        *,
        name: str = "",
    ) -> asyncio.Task[_T]:
        """Supervise this exact task without discarding its result contract."""
        clean_name = self._check_task_admission(name, task)
        if clean_name:
            current = self.named_tasks.get(clean_name)
            if current is not None and current is not task:
                self._forget_task(current)
            self.named_tasks[clean_name] = task
        if task in self.tasks:
            return task
        self.tasks.add(task)
        # Child cleanup tasks inherit this context. Weak references keep an
        # inherited dependency from extending either owner's lifetime.
        supervised: asyncio.Task[object] = task
        lineage = (ref(self), ref(supervised))
        if task is asyncio.current_task(loop=task.get_loop()):
            _TASK_LINEAGE.set((*_TASK_LINEAGE.get(), lineage))
        elif (context := task.get_context()) is not None:
            context.run(_TASK_LINEAGE.set, (*context.get(_TASK_LINEAGE, ()), lineage))

        task.add_done_callback(self._forget_task)
        return task

    @property
    def task_failures(self) -> tuple[CallTaskFailure, ...]:
        return tuple(self._task_failures)

    @property
    def task_failure_count(self) -> int:
        return self._task_failure_count

    def _record_task_result(self, task: asyncio.Task[object],
                            scope: CallTaskScope) -> BaseException | None:
        if task.cancelled() or (error := task.exception()) is None:
            return None
        self._task_failure_count += 1
        self._task_failures.append(CallTaskFailure(self._task_failure_count,
            task.get_name(), scope, type(error).__name__, str(error)))
        _LOGGER.debug("Owned PBX task failed call_id=%s task=%s scope=%s",
            self.call_id, task.get_name(), scope.value,
            exc_info=(type(error), error, error.__traceback__))
        return error

    def _forget_task(self, completed: asyncio.Task[object]) -> None:
        # Reparenting transfers observation along with cancellation ownership.
        # An old owner's already registered callback must not report or act on
        # the task that now belongs to another Call.
        if completed not in self.tasks:
            return
        self._record_task_result(completed, CallTaskScope.OPERATION)
        self.tasks.discard(completed)
        for name, current in tuple(self.named_tasks.items()):
            if current is completed:
                self.named_tasks.pop(name, None)

    def release_task(self, task: asyncio.Task[object]) -> bool:
        """Transfer a background task away from session cancellation."""

        self.ensure_transferable()
        if task not in self.tasks:
            return False
        self.tasks.discard(task)
        for name, owned in tuple(self.named_tasks.items()):
            if owned is task:
                self.named_tasks.pop(name, None)
        return True

    def release_task_name(self, name: str, expected_task: asyncio.Task[object]) -> bool:
        """Retire a completed admission's name while supervising its late I/O.

        A successor may use the name immediately. The predecessor stays in
        this call's task set until its ordinary completion/termination barrier.
        """
        if self.named_tasks.get(name) is not expected_task:
            return False
        self.named_tasks.pop(name)
        return True

    def cleanup_waits_for(self, task: asyncio.Task[object] | None) -> bool:
        """Return whether the terminal barrier is currently draining ``task``."""

        if task is None or self._termination_task is None:
            return False
        if task is self._termination_task or task in self.tasks or task in self.cleanup_tasks:
            return True
        return any(session() is self and (owner() is self._termination_task
                    or owner() in self.tasks or owner() in self.cleanup_tasks)
                   for session, owner in _TASK_LINEAGE.get())

    def create_task(
        self,
        coroutine: Coroutine[object, object, _T],
        *,
        name: str,
    ) -> asyncio.Task[_T]:
        """Admit an owned coroutine before it starts and preserve its result."""
        try:
            self._check_task_admission(name)
        except BaseException:
            if inspect.iscoroutine(coroutine):
                coroutine.close()
            raise
        return self.own_task(create_deferred_task(coroutine, name=name), name=name)

    def create_cleanup_task(self, coroutine: Coroutine[object, object, _T],
                            *, name: str) -> asyncio.Task[_T]:
        """Supervise captured-resource teardown without granting commit rights.

        These tasks are drained rather than cancelled at hangup. A driver may
        still release a late protocol resource after terminal publication; it
        cannot use this lifetime to acquire participants or revive the call.
        """
        task = create_deferred_task(coroutine, name=name)
        self.cleanup_tasks.add(task)
        context = task.get_context()
        if context is not None:
            context.run(_TASK_LINEAGE.set, (*context.get(_TASK_LINEAGE, ()), (ref(self), ref(task))))

        def forget(completed: asyncio.Task[_T]) -> None:
            if completed not in self.cleanup_tasks:
                return
            error = self._record_task_result(completed, CallTaskScope.TEARDOWN)
            self.cleanup_tasks.discard(completed)
            if error is not None:
                _LOGGER.error("PBX captured-resource teardown failed call_id=%s task=%s",
                              self.call_id, completed.get_name(),
                              exc_info=(type(error), error, error.__traceback__))
        task.add_done_callback(forget)
        return task

    async def _close_resources(
        self,
        resources: list[ManagedResource],
        reason: str,
        closed: list[str],
        errors: list[str],
    ) -> None:
        for resource in resources:
            try:
                await resource.close(reason)
                closed.append(resource.name)
            except BaseException as err:  # teardown must continue through all owners
                errors.append(f"resource:{resource.name}:{type(err).__name__}")
                _LOGGER.debug(
                    "PBX session resource cleanup failed call_id=%s resource=%s",
                    self.call_id,
                    resource.name,
                    exc_info=True,
                )

    async def _run_termination(
        self,
        intent: TerminationIntent,
    ) -> SessionTerminationResult:
        current = asyncio.current_task()
        if current is None:
            raise RuntimeError("Call cleanup requires its owned task")
        _TASK_LINEAGE.set((*_TASK_LINEAGE.get(), (ref(self), ref(current))))
        errors: list[str] = list(self._termination_preparation_errors)
        closed_legs: list[str] = []
        closed_resources: list[str] = []
        try:
            if self._termination_preparation is not None:
                await self._termination_preparation.run()
        except BaseException as err:  # signaling failure must not block cleanup
            errors.append(f"signaling:{type(err).__name__}")
            _LOGGER.debug(
                "PBX session terminal signaling failed call_id=%s",
                self.call_id,
                exc_info=True,
            )
        self.artifacts.settle(intent)

        tasks = [
            task
            for task in tuple(self.tasks)
            if task is not current and task is not self._termination_initiator
        ]
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for task, result in zip(tasks, results, strict=True):
                if isinstance(result, BaseException) and not isinstance(
                    result, asyncio.CancelledError
                ):
                    errors.append(f"task:{task.get_name()}:{type(result).__name__}")

        ordered = sorted(
            reversed(self.resources),
            key=lambda resource: int(resource.stage),
            reverse=True,
        )
        before_legs = [
            resource for resource in ordered if resource.stage >= CleanupStage.LEG
        ]
        after_legs = [
            resource for resource in ordered if resource.stage < CleanupStage.LEG
        ]
        await self._close_resources(
            before_legs,
            self.terminal_reason,
            closed_resources,
            errors,
        )

        for leg in reversed(tuple(self.legs.values())):
            try:
                await leg.close(self.terminal_reason)
                closed_legs.append(leg.leg_id)
            except BaseException as err:  # teardown must continue through all legs
                errors.append(f"leg:{leg.leg_id}:{type(err).__name__}")
                _LOGGER.debug(
                    "PBX session leg cleanup failed call_id=%s leg_id=%s",
                    self.call_id,
                    leg.leg_id,
                    exc_info=True,
                )

        await self._close_resources(
            after_legs,
            self.terminal_reason,
            closed_resources,
            errors,
        )
        # A cancelled operation can prepare its rollback while it drains.
        # Those exact-resource tasks remain owned, with no right to mutate a
        # successor, and complete before this session's terminal publication.
        while cleanup := tuple(task for task in self.cleanup_tasks
                               if task is not current and task is not self._termination_initiator):
            results = await asyncio.gather(*cleanup, return_exceptions=True)
            for task, result in zip(cleanup, results, strict=True):
                if isinstance(result, BaseException):
                    errors.append(f"cleanup:{task.get_name()}:{type(result).__name__}")
            self.cleanup_tasks.difference_update(cleanup)
        self._state = intent.state
        self.outcome = intent.reason
        self.phase = SessionPhase.TERMINATED
        result = SessionTerminationResult(
            reason=self.terminal_reason,
            closed_legs=tuple(closed_legs),
            closed_resources=tuple(closed_resources),
            errors=tuple(errors),
        )
        if self._on_terminated is not None:
            try:
                self._on_terminated(self, result)
            except Exception:
                _LOGGER.exception(
                    "PBX session termination observer failed call_id=%s",
                    self.call_id,
                )
        try:
            if self._termination_observer is not None:
                observed = self._termination_observer(self, intent)
                if inspect.isawaitable(observed):
                    await observed
        except BaseException as err:  # projection failure must not block cleanup
            errors.append(f"observer:{type(err).__name__}")
            _LOGGER.debug(
                "PBX session terminal projection failed call_id=%s",
                self.call_id,
                exc_info=True,
            )
            result = SessionTerminationResult(
                reason=self.terminal_reason,
                closed_legs=tuple(closed_legs),
                closed_resources=tuple(closed_resources),
                errors=tuple(errors),
            )
        finally:
            self.terminated.set()
        return result

    async def terminate(self, intent: TerminationIntent, *, preparation: TerminationPreparation | None = None) -> SessionTerminationResult:
        """Terminate once; every caller waits for the same cleanup barrier."""

        return await async_wait_for_cleanup(self.start_termination(intent, preparation=preparation))

    def claim_termination(self, intent: TerminationIntent, *, preparation: TerminationPreparation | None = None) -> bool:
        """Make the terminal decision once without starting resource cleanup.

        A signaling callback may still need to detach a legacy adapter before
        cleanup starts. The session remains the sole owner of the terminal
        transition while the caller completes that synchronous handoff.
        """

        if not isinstance(intent, TerminationIntent):
            raise TypeError("Call termination requires TerminationIntent")
        if not self.live:
            return False
        if preparation is not None:
            # An explicitly prepared adapter result cannot terminate a different
            # session/control, even when its public identifiers happen to match.
            preparation.validate(self)
        elif self._termination_preparer is not None:
            try:
                preparation = self._termination_preparer(self, intent)
                if preparation is not None:
                    preparation.validate(self)
            except BaseException as error:
                # Broken protocol preparation cannot retain call/media ownership.
                self._termination_preparation_errors = (f"prepare:{type(error).__name__}",)
                _LOGGER.exception("Terminal preparation failed call_id=%s", self.call_id)
                preparation = None
        self._termination_preparation = preparation
        self.executor.revoke_all()
        self.dtmf_input.close()
        self.termination_participants = frozenset(self.endpoint_claims)
        self.phase = SessionPhase.TERMINATING
        self._termination_intent = intent
        self.revision += 1
        self.artifacts.trunk_closed = True
        self.event_context.stop_timing()
        self.termination_started.set()
        if self.state_runtime is not None:
            self.state_runtime.notify_terminating(self)
        return True

    def start_termination(
        self,
        intent: TerminationIntent,
        *, preparation: TerminationPreparation | None = None,
    ) -> asyncio.Task[SessionTerminationResult]:
        """Start teardown synchronously and return its unique cleanup barrier.

        Signalling callbacks are deliberately synchronous at several ownership
        boundaries (CANCEL/BYE registry updates, transport disconnects).  They
        must be able to make the session terminal before yielding without
        spawning a second, untracked wrapper task.
        """

        if not isinstance(intent, TerminationIntent):
            raise TypeError("Call termination requires TerminationIntent")
        if self._termination_task is None:
            if self.live:
                self.claim_termination(intent, preparation=preparation)
            elif self.termination_intent is None:
                self._termination_intent = intent
            self._termination_initiator = asyncio.current_task()
            if self._termination_initiator is not None:
                self.tasks.discard(self._termination_initiator)
            self._termination_task = create_deferred_task(
                self._run_termination(self.termination_intent or intent),
                name=f"voip-call-session-terminate-{self.call_id}",
            )
        return self._termination_task


class _SavedCall(NamedTuple):
    session: CallSession
    legs: dict[str, CallLeg]
    resources: list[ManagedResource]
    metadata: dict[str, object]
    claims: dict[str, str]
    tasks: set[asyncio.Task[object]]
    named_tasks: dict[str, asyncio.Task[object]]
    answered: bool
    control: CallControl
    state: CallState
    phase: SessionPhase


class _SavedLeg(NamedTuple):
    leg: CallLeg
    state: CallState
    phase: LegPhase
    role: str
    endpoint_id: str
    sip_call_id: str
    media_client_id: str
    media_ports: tuple[MediaStreamOwner, ...]
    media: MediaLeg | None
    selection: DestinationSelection | None
    observation: MediaObservation | None
    exit_scope: ParticipantExitScope
    driver: LegDriver | None
    offer_peer_leg_id: str
    accepted_media: AcceptedLegMedia | None
    media_receipt: HoldReceipt | None


class SessionHandoff:
    """Undo a synchronous ownership cutover before any resource is destroyed.

    The participating sessions remain the only resource owners. Watcher
    cancellation and retirement must occur after this context commits.
    """

    def __init__(self, registry: CallRegistryOperations | None, *sessions: CallSession) -> None:
        self.registry = registry
        self.sessions = tuple(dict.fromkeys(sessions))
        self.saved: list[_SavedCall] = []
        self.attributes: list[tuple[object, str, object]] = []
        self.index: dict[str, str | None] = {}
        self.claims: dict[str, str] = {}
        self.leg_states: list[_SavedLeg] = []
        self.pending_media: dict[MediaIdentity, tuple[CallSession, str]] = {}
        self.executors: list[tuple[CallExecutor, ExecutorSnapshot]] = []
        self._state_batch: AbstractContextManager[object] | None = None
        self._rollback_guard: AbstractContextManager[None] | None = None

    def preserve(self, owner: object, *names: str) -> None:
        """Retain exact values that this synchronous handoff may change."""
        self.attributes.extend((owner, name, getattr(owner, name)) for name in names)

    def __enter__(self) -> SessionHandoff:
        for session in self.sessions:
            session.ensure_live()
            self.preserve(session, "caller", "callee", "route_kind",
                          "_absorbed_into_call_id", "_absorbed_call_ids",
                          "retired_signaling_ids", "revision", "call_activities", "_pending_activities",
                          "_routing_origin", "_routing_permissions", "_participants",
                          "_relations", "_controllers", "_media_owners", "_observation_only", "_policy", "_parking")
            self.preserve(session.control, "name")
            self.executors.append((session.executor, session.executor.snapshot()))
            self.preserve(session.artifacts, *(item.name for item in fields(CallArtifacts)))
            self.saved.append(_SavedCall(session, dict(session.legs), list(session.resources),
                               dict(session._metadata), dict(session.endpoint_claims),
                               set(session.tasks), dict(session.named_tasks),
                               session.answer_committed, session._control, session._state, session.phase))
            self.leg_states.extend(_SavedLeg(leg, leg.state, leg.phase, leg.role,
                                    leg.endpoint_id, leg.sip_call_id, leg.media_client_id,
                                    leg.media_ports, leg.media,
                                    leg.selection, leg.media_observation, leg.exit_scope,
                                    leg.driver, leg.offer_peer_leg_id,
                                    leg._accepted_media, leg._accepted_media_receipt)
                                   for leg in session.legs.values())
            for key in session.legs:
                if self.registry is not None:
                    self.index[key] = self.registry.leg_index.get(key)
            for endpoint_id in session.endpoint_claims:
                self.claims[endpoint_id] = session.call_id
        if self.registry is not None:
            self.claims = self.registry.endpoint_claim_projection(self.claims)
            self.pending_media = {key: value for key, value in self.registry._pending_media_legs.items()
                                  if value[0] in self.sessions}
        self._rollback_guard = guard_rollback(lambda: all(session.live for session in self.sessions))
        self._rollback_guard.__enter__()
        self._state_batch = self.registry.state_operation() if self.registry is not None else MutationJournal()
        try:
            self._state_batch.__enter__()
            on_rollback(self._restore)
        except BaseException:
            self._rollback_guard.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, error_type: type[BaseException] | None,
                 error: BaseException | None, traceback: TracebackType | None) -> bool | None:
        batch, guard = self._state_batch, self._rollback_guard
        if batch is None or guard is None:
            raise RuntimeError("The ownership handoff was not entered")
        try:
            if error_type is not None:
                return batch.__exit__(error_type, error, traceback)
            try:
                for session in self.sessions:
                    session.state_changed()
            except BaseException as publication_error:
                batch.__exit__(type(publication_error), publication_error,
                               publication_error.__traceback__)
                raise
            return batch.__exit__(None, None, None)
        finally:
            guard.__exit__(None, None, None)

    def _restore(self) -> Literal[False]:
        unpublished_claims: list[tuple[str, str]] = []
        original_tasks: set[asyncio.Task[object]] = set().union(*(saved.tasks for saved in self.saved))
        for executor, snapshot in self.executors:
            executor.restore(snapshot)
        for (leg, state, phase, role, endpoint, wire, media_client, ports,
             media, selection, observation, exit_scope, driver, offer_peer,
             accepted_media, media_receipt) in self.leg_states:
            leg.observe(state, phase)
            leg.role = role
            leg.endpoint_id, leg.sip_call_id = endpoint, wire
            leg.media_client_id = media_client
            leg.offer_peer_leg_id = offer_peer
            leg.media_ports = ports
            leg.media = media
            leg.selection = selection
            leg.media_observation = observation
            leg._accepted_media = accepted_media
            leg._accepted_media_receipt = media_receipt
            leg.exit_scope = exit_scope
            object.__setattr__(leg, "driver", driver)
        for owner, name, value in reversed(self.attributes):
            setattr(owner, name, value)
        for session, legs, resources, metadata, claims, tasks, named, answered, control, state, call_phase in self.saved:
            session.ensure_live()
            unpublished_claims.extend((endpoint_id, session.call_id)
                for endpoint_id in set(session.endpoint_claims) - set(claims))
            for key in set(session.legs) - set(legs):
                if self.registry is not None and self.registry.leg_index.get(key) == session.call_id:
                    self.registry.leg_index.pop(key, None)
            newly_created = session.tasks - original_tasks
            for task in newly_created:
                task.cancel()
            session.tasks = tasks | newly_created
            # Keep cancelled new tasks owned until the ordinary cleanup barrier
            # drains them; no SIP leg or media closer is invoked by rollback.
            session.named_tasks = named
            session.legs = legs
            session.resources = resources
            session._metadata.clear()
            session._metadata.update(metadata)
            session.endpoint_claims = claims
            session.answer_committed, session._control = answered, control
            session._state, session.phase = state, call_phase
        if self.registry is not None:
            for key, owner in self.index.items():
                if owner is None:
                    self.registry.leg_index.pop(key, None)
                else:
                    self.registry.leg_index[key] = owner
        for session in self.sessions:
            for leg in session.legs.values():
                if leg.driver is not None:
                    leg.driver.reparent(session)
        if self.registry is not None:
            for pending_key, pending_owner in tuple(self.registry._pending_media_legs.items()):
                if pending_owner[0] in self.sessions:
                    self.registry._pending_media_legs.pop(pending_key, None)
            self.registry._pending_media_legs.update(self.pending_media)
            self.registry.restore_endpoint_claim_projection(self.claims)
            for endpoint_id, call_id in unpublished_claims:
                # The failed publication may have acquired a previously idle
                # destination. Retire only this call's new claim; a subsequent
                # owner or another still-live session keeps its projection.
                self.registry._release_endpoint_projection(endpoint_id, call_id)
        return False

    def restore(self) -> None:
        """Restore a prepared synchronous cutover after its owner validated it.

        The caller must still own the exact connection it committed. This is
        compensation for a failed preparation/publication, never a generic
        fallback after an application or conversation has completed.
        """
        self._restore()
        for session in self.sessions:
            session.state_changed()
