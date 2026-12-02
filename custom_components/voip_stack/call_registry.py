"""Observable HA call projection and compatibility resource indexes."""

from __future__ import annotations

from .fsm import TerminalReason

import asyncio
import logging
import time
from functools import wraps
from typing import Any, Iterable, Iterator, Literal

from .endpoint_session import (
    LegKind,
    CallEventContext,
    CallLeg,
    CleanupStage,
    EndpointCallSession,
    LegPhase,
    SessionPhase,
    TerminationIntent,
)
from .automation_routing import CALL_EVENT_SCHEMA_VERSION
from .inbound_identity import INBOUND_IDENTITY_KEYS, identity_fields
from .media_reservation import release_media_reservation
from .session_cleanup import async_cleanup_sip_runtime, async_wait_for_cleanup

_LOGGER = logging.getLogger(__name__)

LegRole = Literal[
    "caller",
    "callee",
    "trunk",
    "ha_softphone",
    "esp",
    "softphone",
    "router",
    "assist",
    "local_phone",
]
CallOwner = Literal[
    "", "ha_softphone", "router", "bridge", "assist", "local_bridge", "terminal"
]
TERMINAL_STATES = {
    "idle",
    "busy",
    "declined",
    "cancelled",
    "media_incompatible",
    "transport_unreachable",
    "auth_required_unsupported",
    "protocol_error",
    "error",
}


MAX_TERMINATED_CALL_IDS = 512
_EVENT_IDENTITY_KEYS = (
    "endpoint_id", "source_endpoint_id", "dest_endpoint_id", "target_endpoint_id",
    "device_id", "source_device_id", "dest_device_id", "target_device_id",
    "ingress", "origin",
    *INBOUND_IDENTITY_KEYS, "outbound_trunk_id",
)


def committed_operation(method):
    """Expose nested synchronous registry updates as one completed operation."""
    @wraps(method)
    def apply(self, *args, **kwargs):
        with self.state_operation():
            return method(self, *args, **kwargs)
    return apply


class CallRuntimeApi:
    """Call operations implemented directly by the authoritative runtime."""

    def _set_state(self, session: EndpointCallSession, state: str) -> bool:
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
        if state in TERMINAL_STATES and context.connected_at and context.duration_seconds is None:
            context.duration_seconds = max(
                0, round(time.monotonic() - context.connected_at)
            )

    @staticmethod
    def _event_identity_fields(
        metadata: dict[str, Any], endpoint_claims: Iterable[str] = ()
    ) -> dict[str, Any]:
        fields = {
            key: metadata[key]
            for key in _EVENT_IDENTITY_KEYS
            if key in metadata and (
                key in INBOUND_IDENTITY_KEYS or metadata[key] not in (None, "")
            )
        }
        participants = {
            str(fields[key]).strip()
            for key in _EVENT_IDENTITY_KEYS[:4]
            if key in fields
        }
        participants.update(endpoint_claims)
        participants.discard("")
        if participants:
            fields["participant_endpoint_ids"] = sorted(participants)
        return fields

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

    def sip_client_for(self, call_id: str) -> Any | None:
        session = self.get_session(self.resolve_session_id(call_id))
        if session is not None:
            leg = session.legs.get(call_id)
            if leg is not None and leg.dialog is not None:
                return leg.dialog
            client = next((leg.dialog for leg in session.legs.values()
                if leg.sip_call_id == call_id and leg.dialog is not None), None)
            if client is not None:
                return client
        # A self-call's UAC can move while its UAS still owns the wire ID.
        # The reserved UAC identity already has its own current parent index.
        uac_id = f"uac:{call_id}"
        parent = self.get_session(self.resolve_session_id(uac_id))
        leg = parent.legs.get(uac_id) if parent is not None else None
        return leg.dialog if leg is not None and leg.sip_call_id == call_id else None

    def client_leg_for(self, client: Any, *, call_id: str = "") -> CallLeg | None:
        """Resolve one exact UAC owner independently of its SIP wire Call-ID.

        A call to our own listener has a UAC and a UAS with the same wire
        identifier. They retain separate CallLegs, transports and contracts.
        The client object identifies its side without guessing from the
        current application owner or from the incoming leg's media.
        """
        if client is None:
            return None
        if not call_id:
            binding = getattr(client, "_media_signaling", None)
            bound_leg = getattr(binding, "leg", None)
            if bound_leg is not None and getattr(binding, "registry", None) is self:
                parent = self.get_session(self.resolve_session_id(bound_leg.leg_id))
                if (parent is not None and parent.legs.get(bound_leg.leg_id) is bound_leg
                        and bound_leg.dialog is client):
                    return bound_leg
        wire_id = str(getattr(getattr(client, "dialog_ids", None), "call_id", ""))
        identities = (call_id,) if call_id else (wire_id, f"uac:{wire_id}")
        for identity in identities:
            session = self.get_session(self.resolve_session_id(identity))
            if session is not None:
                leg = next((leg for leg in session.legs.values() if leg.dialog is client), None)
                if leg is not None:
                    return leg
        return None

    def sip_client_items(self) -> Iterator[tuple[str, Any]]:
        return (
            (leg.sip_call_id or leg.leg_id, leg.dialog)
            for session in self.sessions.values()
            for leg in session.legs.values()
            if leg.dialog is not None
        )

    def source_sip_client_for(self, call_id: str) -> Any | None:
        session = self.get_session(self.resolve_session_id(call_id))
        if session is None:
            return None
        clients = [leg.dialog for leg in session.legs.values()
                   if leg.role == "caller" and leg.dialog is not None
                   and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}]
        return clients[0] if len(clients) == 1 else None

    def bridge_link_for(self, call_id: str) -> str:
        session = self.get_session(call_id)
        return (
            str(session.metadata.get("bridge_dest_call_id") or "")
            if session is not None
            else ""
        )

    def bridge_link_items(self) -> Iterator[tuple[str, str]]:
        return (
            (call_id, dest_call_id)
            for call_id in self.sessions
            if (dest_call_id := self.bridge_link_for(call_id))
        )

    def endpoint_claims_for(self, call_id: str) -> dict[str, str]:
        session = self.get_session(self.resolve_session_id(call_id))
        return session.endpoint_claims if session is not None else {}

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

    def set_pending_route(self, call_id: str, route: dict[str, Any]) -> None:
        """Begin routing on the authoritative owner and attach its decision state."""

        if self.get_session(call_id) is None:
            self.upsert(call_id, state="connecting", owner="router")

        self._set_artifact(call_id, "pending_route", route)
        self.remember_invite_identity(call_id, route.get("invite"))

    def take_pending_route(self, call_id: str) -> dict[str, Any] | None:
        """Detach route state from its authoritative call generation."""

        return self._take_artifact(call_id, "pending_route")

    def set_pending_invite(self, call_id: str, invite: Any) -> None:
        """Attach an INVITE to the sole current call owner."""

        self._set_artifact(call_id, "pending_invite", invite)
        self.remember_invite_identity(call_id, invite)

    def remember_invite_identity(self, call_id: str, invite: Any) -> None:
        """Retain the first ingress identity while routing changes destinations."""
        session = self.get_session(call_id)
        if session is not None:
            if getattr(invite, "received_via_trunk", False):
                session.metadata.setdefault("ingress", "trunk")
                session.metadata.setdefault("origin", "trunk")
            if (getattr(invite, "authenticated_username", "")
                    and not getattr(invite, "received_via_trunk", False)
                    and not getattr(invite, "identified_source_endpoint_id", "")):
                session.metadata.setdefault("registration_only_caller", invite.authenticated_username)
            for key, value in identity_fields(invite).items():
                if value or (
                    getattr(invite, "received_via_trunk", False) and hasattr(invite, key)
                ):
                    session.metadata.setdefault(key, value)
            inbound = str(getattr(invite, "trunk_id", "") or "")
            outbound = str(getattr(invite, "outbound_trunk_id", "") or "")
            if inbound:
                session.metadata.setdefault("inbound_trunk_id", inbound)
            if outbound:
                session.metadata.setdefault("outbound_trunk_id", outbound)

    def take_pending_invite(self, call_id: str) -> Any | None:
        """Take an INVITE without mutating a detached compatibility view."""

        return self._take_artifact(call_id, "pending_invite")

    def _retire_observation(self, session: EndpointCallSession) -> None:
        """Drop derived indexes after authoritative cleanup completes."""

        call_id = session.call_id
        self._remember_terminated(call_id, generation=session.generation)
        context = session.event_context
        context.terminal_identity_fields = self._event_identity_fields(session.metadata, session.endpoint_claims)
        context.terminal_identity_fields.update(self._correlation_fields(session))
        terminal_endpoints = set(
            self._event_identity_fields(session.metadata, session.endpoint_claims).get(
                "participant_endpoint_ids", ()
            )
        )
        terminal_endpoints.update(
            str(value or "").strip()
            for value in (session.metadata.get("ring_endpoint_ids") or ())
        )
        terminal_endpoints.discard("")
        context.terminal_endpoint_ids = frozenset(terminal_endpoints)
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
            context = terminal[1]
            if context.terminal_identity_fields.get("absorbed_into_call_id"):
                return endpoint_id in context.terminal_endpoint_ids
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

    def begin_termination(
        self,
        call_id: str,
        intent: TerminationIntent,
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
                generation=session.generation,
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
        if session is not None:
            session.revision += 1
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
    def observe_external_state(self, call_id: str, state: str, *, endpoint_id="",
                               direction="", caller="", callee="") -> bool:
        """Own passive transport observations without overwriting a PBX call."""
        call_id = self.resolve_session_id(str(call_id or "").strip())
        if not call_id:
            return False
        session = self.sessions.get(call_id)
        if session is not None and not session.metadata.get("event_only"):
            return False
        if session is None and state in TERMINAL_STATES and self.is_terminated(call_id):
            return False
        session = session or self.ensure_session(call_id, event_only=True)
        session.caller, session.callee = caller or session.caller, callee or session.callee
        if endpoint_id:
            session.metadata["source_endpoint_id" if direction == "outgoing" else "dest_endpoint_id"] = endpoint_id
            self.observe_leg(call_id, f"physical:{endpoint_id}", role="esp",
                             endpoint_id=endpoint_id, state=state,
                             generation=session.generation)
        if state in TERMINAL_STATES:
            session.apply_observation(state, SessionPhase.TERMINATED)
            self._retire_observation(session)
            self.sessions.pop(call_id, None)
            self._publish_terminal_state(session)
        else:
            self._set_state(session, state)
            session.state_changed()
        return True

    def event_fields(self, call_id: str, state: str) -> dict[str, Any]:
        """Read committed automation fields without changing the call."""
        call_id = str(call_id or "").strip()
        state = str(state or "").strip()
        if not call_id:
            return {
                "schema_version": CALL_EVENT_SCHEMA_VERSION,
                "sequence": 0,
                "revision": 0,
                "generation": 0,
                "pbx_phase": "",
                "owner": "",
                "previous_state": "",
                "route_history": [],
            }
        call_id = self._event_session_id(call_id)
        session = self.sessions.get(call_id)
        terminal = self.terminated_call_ids.get(call_id)
        summary = terminal[1] if terminal is not None else None
        if session is None:
            context = summary if summary is not None else CallEventContext()
            revision = 0
            generation = terminal[0] if terminal is not None else 0
            phase = SessionPhase.TERMINATED.value
            owner = "terminal"
            metadata = context.terminal_identity_fields
        else:
            context = session.event_context
            revision = session.revision
            generation = session.generation
            phase = session.phase.value
            owner = session.owner
            metadata = session.metadata
        fields = {
            "schema_version": CALL_EVENT_SCHEMA_VERSION,
            "sequence": context.sequence,
            "revision": revision,
            "generation": generation,
            "pbx_phase": phase,
            "owner": owner,
            "previous_state": context.previous_state,
            "route_history": [dict(item) for item in context.route_history],
        }
        if state in TERMINAL_STATES and context.duration_seconds is not None:
            fields["duration_seconds"] = context.duration_seconds
        # Event entities must be attributed from call ownership, never by
        # resolving a caller-controlled display name. Preserve the explicit
        # source/destination metadata and include every atomically claimed
        # phone for ring groups and conferences.
        fields.update(
            self._event_identity_fields(
                metadata,
                session.endpoint_claims if session is not None else context.terminal_endpoint_ids,
            )
        )
        fields.update(self._correlation_fields(session) if session is not None else {
            key: metadata[key] for key in ("absorbed_into_call_id", "absorbed_call_ids")
            if key in metadata
        })
        return fields

    def claim_terminal_summary(self, call_id: str) -> bool:
        """Claim the single Logbook summary emitted for one logical call."""

        call_id = self._event_session_id(str(call_id or "").strip())
        context = self.event_context(call_id)
        if context is None or context.terminal_summary_claimed:
            return False
        context.terminal_summary_claimed = True
        return True

    def event_context(self, call_id: str) -> CallEventContext | None:
        """Return the current automation event context for a call or leg."""
        call_id = self._event_session_id(str(call_id or "").strip())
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
    ) -> list[dict[str, Any]]:
        """Append one bounded routing decision to the call history."""
        call_id = self.resolve_session_id(str(call_id or "").strip())
        session = self.sessions.get(call_id)
        if session is None:
            session = self.ensure_session(call_id, event_only=True)
        context = session.event_context
        if str(action or "").strip() in {"forward", "bridge"}:
            context.route_hops += 1
        context.route_history.append(
            {
                "action": str(action or "").strip(),
                "destination": str(destination or "").strip(),
                "source": str(source or "automation").strip(),
            }
        )
        del context.route_history[:-8]
        session.revision += 1
        return [dict(item) for item in context.route_history]

    @committed_operation
    def upsert(
        self,
        call_id: str,
        *,
        state: str,
        caller: str = "",
        callee: str = "",
        route_kind: str = "",
        ingress: str = "",
        origin: str = "",
        terminal_reason: str = "",
        owner: CallOwner = "",
        **metadata: Any,
    ) -> EndpointCallSession:
        ownership_metadata = dict(metadata)
        if ingress:
            ownership_metadata["ingress"] = ingress
        if origin:
            ownership_metadata["origin"] = origin
        authoritative = self.ensure_session(
            call_id,
            caller=caller,
            callee=callee,
            route_kind=route_kind,
            **ownership_metadata,
        )
        session = authoritative
        changed = False
        if session.metadata.pop("event_only", False):
            # An observable route event may precede materialisation of the
            # authoritative call. Once an owner upserts the call, terminal UI
            # projections must no longer retire that live generation.
            changed = True
        if state and self._set_state(session, state):
            changed = True
        for attribute, value in (
            ("owner", owner),
            ("caller", caller),
            ("callee", callee),
            ("route_kind", route_kind),
            ("terminal_reason", terminal_reason),
        ):
            if value and getattr(session, attribute) != value:
                setattr(session, attribute, value)
                changed = True
        clean_metadata = {
            key: value
            for key, value in ownership_metadata.items()
            if value not in (None, "")
        }
        if any(
            session.metadata.get(key) != value for key, value in clean_metadata.items()
        ):
            session.metadata.update(clean_metadata)
            changed = True
        if changed:
            session.revision += 1
        self._commit_browser_state(session, state)
        session.state_changed()
        return session

    def _commit_browser_state(self, session: EndpointCallSession, state: str) -> None:
        """Commit the selected browser leg, retaining an already answered caller."""
        if not session.live or not state:
            return
        directory = self._endpoint_registry
        endpoint_id = ""
        for key in ("endpoint_id", "dest_endpoint_id"):
            candidate = str(session.metadata.get(key) or "")
            if not candidate:
                continue
            if directory is not None and hasattr(directory, "get"):
                endpoint = directory.get(candidate)
                if endpoint is None or not endpoint.supports_ha_client:
                    continue
            endpoint_id = candidate
            break
        if not endpoint_id:
            return
        leg_id = f"browser:{endpoint_id}"
        previous = session.legs.get(leg_id)
        leg = previous
        if leg is not None and leg.phase in {LegPhase.CLOSING, LegPhase.CLOSED}:
            leg = None
        if leg is None:
            leg = next((candidate for candidate in session.legs.values()
                if candidate.kind is LegKind.BROWSER and candidate.dialog is None
                and candidate.endpoint_id == endpoint_id
                and candidate.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}), None)
            if leg is not None:
                leg_id = leg.leg_id
            elif previous is not None:
                # Projecting a new owner cannot revive an earlier attempt.
                return
        if leg is not None:
            connection = self.resource_for(session.call_id, "browser_connection")
            attachment = getattr(leg.frame_transport, "attachment", None)
            if (connection is not None and not connection.closed.is_set()
                    and (leg is connection.caller_leg or leg is connection.callee_leg)
                    and attachment is not None and attachment.current
                    and attachment.owner is connection):
                # Routing/session observations do not answer or re-ring a
                # participant whose actual frame consumer is still the local
                # bridge. Its answer/observe_leg boundary owns that state.
                return
        # A session observation updates an existing participant. Only the
        # endpoint driver that admitted a browser offer may create that leg.
        # Releasing its claim or closing it must never be undone by projection.
        if (leg is None or endpoint_id not in session.endpoint_claims
                or leg.phase in {LegPhase.CLOSING, LegPhase.CLOSED}):
            return
        if (leg.phase in {LegPhase.ANSWERED, LegPhase.HELD}
                and state in {"new", "calling", "connecting", "ringing", "remote_ringing"}):
            return
        if leg is not None and leg.state == state:
            return
        self.observe_leg(session.call_id, leg_id, role="ha_softphone",
                         endpoint_id=endpoint_id, state=state,
                         generation=session.generation)

    @committed_operation
    def transition(
        self,
        call_id: str,
        *,
        state: str = "",
        owner: CallOwner | None = None,
        outcome: str | None = None,
        caller: str = "",
        callee: str = "",
        route_kind: str = "",
        expected_revision: int | None = None,
        expected_generation: int | None = None,
        expected_owner: CallOwner | None = None,
        expected_control: object | None = None,
        control: object | None = None,
        **metadata: Any,
    ) -> EndpointCallSession | None:
        """Apply one guarded control mutation and advance its revision once."""
        session_id = self.resolve_session_id(str(call_id or "").strip())
        session = self.sessions.get(session_id)
        if session is None:
            return None
        if not session.live:
            return None
        if expected_revision is not None and session.revision != int(expected_revision):
            return None
        if expected_generation is not None and session.generation != int(
            expected_generation
        ):
            return None
        if expected_owner is not None and session.owner != expected_owner:
            return None
        if expected_control is not None and session.control is not expected_control:
            return None
        if session.state in TERMINAL_STATES:
            return None
        if state:
            self._set_state(session, state)
        if owner is not None:
            session.owner = owner
        if control is not None:
            session.restore_control(control)
        if outcome is not None:
            session.outcome = outcome
        if caller:
            session.caller = caller
        if callee:
            session.callee = callee
        if route_kind:
            session.route_kind = route_kind
        session.metadata.update(
            {key: value for key, value in metadata.items() if value not in (None, "")}
        )
        session.revision += 1
        self._commit_browser_state(session, state)
        session.state_changed()
        return session

    def is_current(
        self,
        call_id: str,
        *,
        revision: int,
        generation: int | None = None,
        owner: CallOwner | None = None,
        control: object | None = None,
    ) -> bool:
        """Return whether an asynchronous callback still owns this revision."""
        session = self.sessions.get(self.resolve_session_id(str(call_id or "").strip()))
        return bool(
            session is not None
            and session.revision == int(revision)
            and (generation is None or session.generation == int(generation))
            and (owner is None or session.owner == owner)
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
            and session.state not in TERMINAL_STATES
            and not self.is_terminated(call_id, generation=generation)
        )

    @committed_operation
    def add_leg(
        self,
        call_id: str,
        leg_id: str,
        *,
        role: LegRole,
        state: str = "",
        sip_call_id: str = "",
        selection=None,
        **metadata: Any,
    ) -> CallLeg:
        session = self.sessions.get(call_id)
        if session is None:
            session = self.upsert(call_id, state=state or "active", **metadata)
        else:
            clean_metadata = {
                key: value for key, value in metadata.items() if value not in (None, "")
            }
            if any(
                session.metadata.get(key) != value
                for key, value in clean_metadata.items()
            ):
                session.metadata.update(clean_metadata)
                session.revision += 1
        self.observe_leg(
            call_id,
            leg_id,
            role=role,
            state=state,
            sip_call_id=sip_call_id or leg_id,
            endpoint_id=str(metadata.get("endpoint_id") or ""),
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
            generation=session.generation,
        ):
            if self.leg_index.get(leg_id) == session_id:
                self.leg_index.pop(leg_id, None)
            session.revision += 1
            return leg
        return None

    async def close_leg(
        self,
        call_id: str,
        leg_id: str,
        *,
        reason: str,
    ) -> bool:
        """Close one failed fork leg without escaping session ownership."""

        session_id = self.resolve_session_id(call_id)
        session = self.sessions.get(session_id)
        if session is None or not session.live:
            return False
        current_leg = session.legs.get(leg_id)
        if current_leg is None:
            return False
        token, control = session.token, session.control
        watcher = (session.named_tasks.get(f"client_watcher:{current_leg.sip_call_id or leg_id}")
                   if current_leg.dialog is not None else None)
        if watcher is not None:
            session.release_task(watcher)
            if watcher is not asyncio.current_task() and not watcher.done():
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
        # Draining a cancelled watcher is an asynchronous ownership boundary.
        # A successor may retain this participant or reuse its wire identity.
        if (self.get_session(token.call_id, generation=token.generation) is not session
                or not session.live or session.control is not control
                or session.legs.get(leg_id) is not current_leg):
            return False
        leg = self.remove_leg(session_id, leg_id)
        if leg is None:
            return False
        await leg.close(reason)
        return True

    @committed_operation
    def attach_sip_client(
        self,
        source_call_id: str,
        dest_call_id: str,
        client: Any,
        *,
        role: LegRole = "callee",
        state: str = "",
        endpoint_id: str = "",
        trunk_id: str | None = None,
        selection=None,
    ) -> None:
        session_id = self.resolve_session_id(str(source_call_id or "").strip())
        session = self.sessions.get(session_id)
        if session is None:
            raise RuntimeError(f"call session {source_call_id!r} is unavailable")
        # Reattaching the watcher must retain a separately identified UAC;
        # its wire Call-ID can also name an incoming leg in this same call.
        existing_leg = self.client_leg_for(client, call_id=session_id)
        leg_id = existing_leg.leg_id if existing_leg is not None else dest_call_id
        wire_id = str(getattr(getattr(client, "dialog_ids", None), "call_id", "") or dest_call_id)

        async def _relay_refer(target: Any) -> int:
            current = self.get_session(session_id)
            if current is not session or not current.live:
                return 503
            current_leg = current.legs.get(leg_id)
            if current_leg is None or current_leg.phase in {LegPhase.CLOSING, LegPhase.CLOSED}:
                return 481
            handler = self.refer_call
            if handler is None:
                return 503
            try:
                return await handler(wire_id, target, source_client=client)
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOGGER.exception("SIP REFER routing failed call_id=%s", dest_call_id)
                return 500

        application = self.component("sip_application")
        if application is not None and hasattr(client, "retain_signaling"):
            client.retain_signaling = application.retain_signaling
            client.observe_event_owner = application.observe_event_owner
            client.release_event_owner = application.release_event_owner
            client.archive_responses = application.archive_responses
        if hasattr(client, "on_refer") and client.on_refer is None:
            client.on_refer = _relay_refer

        async def _close_client(_reason: str) -> None:
            await async_cleanup_sip_runtime(client=client, terminate_client=True)

        self.observe_leg(
            session_id,
            leg_id,
            role=role,
            state=state,
            endpoint_id=endpoint_id,
            sip_call_id=wire_id,
            dialog=client,
            closer=_close_client,
            generation=session.generation,
        )
        self.leg_index[leg_id] = session_id
        if trunk_id is not None:
            session.legs[leg_id].trunk_id = trunk_id
        if selection is not None:
            session.legs[leg_id].selection = selection
        if self.media_signaling_factory is not None and hasattr(client, "on_media_update"):
            self.media_signaling_factory(client)
        elif (binding := getattr(client, "_media_signaling", None)) is not None:
            binding.leg = session.legs[leg_id]
            binding.leg.signaling = binding

    def attach_client_watcher(self, call_id: str, task: Any) -> None:
        client = self.sip_client_for(call_id)
        leg = self.client_leg_for(client)
        session_id = self.resolve_session_id(leg.leg_id if leg is not None else str(call_id or "").strip())
        session = self.sessions.get(session_id)
        if session is None:
            raise RuntimeError(f"call session {call_id!r} is unavailable")
        self.own_task(
            session_id,
            task,
            name=f"client_watcher:{leg.sip_call_id if leg is not None else call_id}",
            generation=session.generation,
        )

    @committed_operation
    def attach_inbound_dialog(
        self, source_call_id: str, dialog_call_id: str, server: Any, *,
        endpoint_id: str, expected_generation: int,
    ) -> CallLeg:
        """Join a listener-owned SIP dialog to an existing call.

        The listener already receives its BYE and re-INVITE requests. It keeps
        that signaling ownership; the call session owns only the leg's cleanup.
        No outbound client or additional dialog reader is created.
        """
        session = self.get_session(source_call_id, generation=expected_generation)
        if session is None or not session.live:
            raise RuntimeError("The call ended before the incoming dialog joined")
        if (not dialog_call_id or dialog_call_id == source_call_id
                or dialog_call_id in self.sessions or dialog_call_id in self.leg_index):
            raise ValueError("The incoming dialog already belongs to a call")
        if server.dialog_key(dialog_call_id) is None:
            raise ValueError("The SIP listener does not own the incoming dialog")

        async def close(_reason):
            await server.async_send_bye(dialog_call_id)

        self.observe_leg(
            source_call_id, dialog_call_id, role="callee", state="in_call",
            sip_call_id=dialog_call_id, endpoint_id=endpoint_id,
            closer=close, generation=expected_generation,
        )
        self.leg_index[dialog_call_id] = source_call_id
        return session.legs[dialog_call_id]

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

    def take_media(
        self,
        call_id: str,
        *,
        provisional: bool = False,
        default: Any | None = None,
    ) -> Any:
        session_id = self.resolve_session_id(str(call_id or "").strip())
        session = self.sessions.get(session_id)
        prefix = "preanswered" if provisional else "softphone_media"
        media = self.resource_for(call_id, prefix)
        if media is None:
            media = default
        if media is default or session is None:
            return media
        self.release_resource(
            session_id,
            f"{prefix}:{call_id}",
            value=media,
            generation=session.generation,
        )
        return media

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

    @staticmethod
    def _correlation_fields(session: EndpointCallSession) -> dict[str, Any]:
        fields = {}
        if session.absorbed_into_call_id:
            fields["absorbed_into_call_id"] = session.absorbed_into_call_id
        if session.absorbed_call_ids:
            fields["absorbed_call_ids"] = list(session.absorbed_call_ids)
        return fields

    def _event_session_id(self, call_id: str) -> str:
        if call_id in self.sessions:
            return call_id
        terminal = self.terminated_call_ids.get(call_id)
        if (terminal is not None and terminal[1] is not None
                and terminal[1].terminal_identity_fields.get("absorbed_into_call_id")):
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
            retained_id = terminal[1].terminal_identity_fields.get("absorbed_into_call_id")
            if retained_id:
                return str(retained_id)
        retained = self.sessions.get(self.resolve_session_id(call_id))
        if retained is not None and call_id in retained.absorbed_call_ids:
            return retained.call_id
        return ""

    def control_session(self, call_id: str) -> EndpointCallSession | None:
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
            or observation.metadata.get("event_only") is not True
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
    ) -> EndpointCallSession:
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
            session.metadata.get("local_bridge")
            or "controller_user_ids" in session.metadata
        ))
        if scoped:
            controllers = dict(session.metadata.get("controller_user_ids") or {})
            current_user_id = str(controllers.get(requested_endpoint_id) or "").strip()
        else:
            current_user_id = str(
                session.metadata.get("controller_user_id") or ""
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
                session.metadata["controller_user_ids"] = controllers
            else:
                session.metadata["controller_user_id"] = requested_user_id
            changed = True
        if context is not None and session.metadata.get("ha_context") is None:
            session.metadata["ha_context"] = context
            changed = True
        if changed:
            session.revision += 1
        return session

    def scope_controllers_by_endpoint(
        self,
        call_id: str,
        source_endpoint_id: str,
    ) -> EndpointCallSession:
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
        controllers = dict(session.metadata.get("controller_user_ids") or {})
        controller_user_id = str(
            session.metadata.get("controller_user_id") or ""
        ).strip()
        current = str(controllers.get(endpoint_id) or "").strip()
        if controller_user_id and current and current != controller_user_id:
            raise ValueError(
                f"call_id {session_id} endpoint {endpoint_id} "
                "is already controlled by another HA user"
            )
        if controller_user_id:
            controllers[endpoint_id] = controller_user_id
        session.metadata.pop("controller_user_id", None)
        session.metadata["controller_user_ids"] = controllers
        if not session.metadata.get("local_bridge"):
            session.metadata["local_bridge"] = True
        session.revision += 1
        return session

    def ha_context(self, call_id: str) -> Any | None:
        """Return the original HA Context for a call or one of its legs."""

        session = self.sessions.get(self.resolve_session_id(str(call_id or "").strip()))
        return session.metadata.get("ha_context") if session is not None else None

    def _discard_dark_session(
        self,
        call_id: str,
        intent: TerminationIntent,
    ) -> EndpointCallSession | None:
        """Synchronously discard an I/O-free session used by pure model tests."""

        session_id = self.resolve_session_id(str(call_id or "").strip())
        session = self.sessions.get(session_id)
        if session is None:
            return None
        self.release_endpoint_claims(session_id)
        self.forget_bridge_link(session_id)
        session.artifacts.settle()
        session.owner = "terminal"
        session.outcome = intent.reason
        session.terminal_reason = intent.reason
        session.apply_observation(intent.public_state, None)
        session.revision += 1
        self._retire_observation(session)
        self.sessions.pop(session_id, None)
        return session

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
    ) -> EndpointCallSession | None:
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
                generation=session.generation,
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

    @committed_operation
    def register_bridge(
        self,
        *,
        source_call_id: str,
        dest_call_id: str,
        client: Any,
        lifecycle_task: Any | None = None,
        state: str,
        caller: str = "",
        callee: str = "",
        route_kind: str = "",
        ingress: str = "",
        origin: str = "",
        source_role: LegRole = "caller",
        source_leg_id: str = "",
        dest_role: LegRole = "callee",
        source_state: str = "",
        dest_state: str = "",
        expected_generation: int | None = None,
    ) -> EndpointCallSession | None:
        """Attach one destination dialog and its mandatory lifecycle owner.

        Async dial/fork tasks may finish after the source transaction has
        already been cancelled.  The generation guard must run before any
        bridge index is mutated, otherwise a late winner can recreate a
        terminal session and leak its client or relay.

        Production registries are bound to a session owner.  Requiring the
        lifecycle task at this boundary makes it impossible for a route to
        create a bridge whose destination BYE is never observed.
        """

        if expected_generation is not None and not self.is_generation_current(
            source_call_id,
            expected_generation,
        ):
            return None
        if lifecycle_task is None and self.active:
            raise ValueError("SIP bridge requires a lifecycle task")
        existing = self.get_session(source_call_id)
        source_id = source_leg_id or source_call_id
        if source_leg_id:
            source_leg = existing.legs.get(source_leg_id) if existing is not None else None
            if source_leg is None or source_leg.phase in {LegPhase.CLOSING, LegPhase.CLOSED}:
                raise RuntimeError("The retained bridge source leg is unavailable")
        elif existing is not None and source_call_id in existing.retired_signaling_ids:
            sources = [leg for leg in existing.legs.values()
                       if leg.role == source_role and leg.leg_id != dest_call_id
                       and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}]
            if len(sources) != 1:
                raise RuntimeError("The retained bridge source leg is ambiguous")
            source_id = sources[0].leg_id
        session = self.upsert(
            source_call_id,
            state=state,
            owner="bridge",
            caller=caller,
            callee=callee,
            route_kind=route_kind,
            ingress=ingress,
            origin=origin,
        )
        self.set_bridge_link(source_call_id, dest_call_id)
        self.add_leg(
            source_call_id,
            source_id,
            role=source_role,
            state=source_state or state,
            endpoint_id=str(session.metadata.get("source_endpoint_id") or ""),
        )
        destination = self.client_leg_for(client, call_id=source_call_id)
        destination_id = destination.leg_id if destination is not None else dest_call_id
        self.add_leg(
            source_call_id, destination_id, role=dest_role, state=dest_state or state,
            sip_call_id=str(getattr(getattr(client, "dialog_ids", None), "call_id", "") or dest_call_id),
            endpoint_id=str(session.metadata.get("dest_endpoint_id") or session.metadata.get("target_endpoint_id") or ""),
        )
        self.attach_sip_client(
            source_call_id,
            destination_id,
            client,
            role=dest_role,
            state=dest_state or state,
        )
        if lifecycle_task is not None:
            self.attach_client_watcher(dest_call_id, lifecycle_task)
        return session

    def clear_runtime(self) -> None:
        if self.calls:
            raise RuntimeError("cannot clear projection before PBX shutdown")
        self._release_all_endpoint_claims()
        self.sessions.clear()
        self.leg_index.clear()
        self.terminated_call_ids.clear()

    def active_count(self, *, include_ha_softphone: bool = True) -> int:
        count = 0
        for session in self.sessions.values():
            if session.state in TERMINAL_STATES or session.metadata.get("event_only"):
                continue
            if include_ha_softphone or not any(
                leg.role == "ha_softphone" for leg in session.legs.values()
            ):
                count += 1
        return count

    def snapshot(self, *, call_ids: Iterable[str] | None = None) -> dict[str, Any]:
        """Describe the registry, optionally limited to existing call owners."""
        scope = None if call_ids is None else frozenset(call_ids)
        identities = None if scope is None else scope | frozenset(
            identity for call_id in scope if (session := self.sessions.get(call_id)) is not None
            for leg in session.legs.values() for identity in (leg.leg_id, leg.sip_call_id)
            if identity
        )

        def scoped(items):
            return {key: value for key, value in dict(items).items()
                    if identities is None or key in identities or self.resolve_session_id(key) in scope}

        sessions = scoped(self.sessions)
        pending_routes = scoped(self.artifact_items("pending_route"))
        pending_invites = scoped(self.artifact_items("pending_invite"))
        preanswered = scoped(self.resources_snapshot("preanswered"))
        media = scoped(self.resources_snapshot("softphone_media"))
        bridges = scoped(self.bridge_links_snapshot())
        claims = scoped(self.endpoint_claims_snapshot())
        resource_counts = {
            "sessions": len(sessions),
            "legs": sum(len(session.legs) for session in sessions.values()),
            "pending_routes": len(pending_routes),
            "pending_invites": len(pending_invites),
            "preanswered": len(preanswered),
            "softphone_media": len(media),
            "sip_clients": len(scoped(self.sip_clients_snapshot())),
            "client_watchers": len(scoped(self.client_watchers_snapshot())),
            "relays": len(scoped(self.relays_snapshot())),
            "bridges": len(bridges),
            "endpoint_claims": sum(len(item) for item in claims.values()),
        }
        return {
            "sessions": len(sessions),
            "active_sessions": sum(session.live for session in sessions.values()) if scope is not None else self.active_count(),
            "terminated_calls": 0 if scope is not None else len(self.terminated_call_ids),
            "resource_counts": resource_counts,
            "call_ids": sorted(sessions),
            "pending_call_ids": sorted(pending_invites),
            "media_call_ids": sorted(media),
            "bridge_call_ids": sorted(bridges),
            "endpoint_claims": {
                call_id: dict(item) for call_id, item in sorted(claims.items())
            },
        }
