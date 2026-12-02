"""Immutable call preconditions shared by PBX operations and HA adapters."""

from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from .call_activity import CallActivity

if TYPE_CHECKING:
    from .endpoint_session import EndpointCallSession


@dataclass(frozen=True, slots=True)
class LegSnapshot:
    leg_id: str
    endpoint_id: str
    sip_call_id: str
    role: str
    state: str
    phase: str
    media_observation: Any = None


@dataclass(frozen=True, slots=True)
class CallStateSnapshot:
    """Immutable result of a committed mutation, never a second call owner."""

    call_id: str
    generation: int
    owner: str
    state: str
    phase: str
    caller: str
    callee: str
    route_kind: str
    legs: tuple[LegSnapshot, ...]
    participants: tuple[str, ...]
    topology: tuple[tuple[str, str], ...]
    media_contracts: tuple[tuple[str, tuple[str, ...]], ...]
    revision: int = field(compare=False)
    sequence: int = field(compare=False)
    absorbed_into_call_id: str = ""
    absorbed_call_ids: tuple[str, ...] = ()
    activities: tuple[CallActivity, ...] = ()
    presentation_facts: tuple[tuple[str, Any], ...] = ()

    def without_media_observations(self):
        """The call occurrence, excluding a participant's media acknowledgement.

        A camera refusal still refreshes its view, but it does not invalidate
        an unchanged call-state guard. Ownership, phases, topology, activities
        and accepted contracts retain their ordinary occurrence semantics.
        """
        return replace(self, legs=tuple(replace(leg, media_observation=None) for leg in self.legs))

    @classmethod
    def capture(cls, session: "EndpointCallSession", media_contracts=()) -> "CallStateSnapshot":
        return cls(
            session.call_id, session.generation, session.owner, session.state,
            session.phase.value, session.caller, session.callee, session.route_kind,
            tuple(LegSnapshot(leg.leg_id, leg.endpoint_id, leg.sip_call_id,
                              leg.role, leg.state, leg.phase.value, leg.media_observation)
                  for leg in session.legs.values()),
            tuple(sorted(session.endpoint_claims)),
            tuple((key, str(session.metadata.get(key) or "")) for key in (
                "source_endpoint_id", "dest_endpoint_id", "target_endpoint_id",
                "endpoint_id", "connected_party", "bridge_dest_call_id",
            )),
            tuple(media_contracts),
            session.revision, session.event_context.sequence,
            session.absorbed_into_call_id, session.absorbed_call_ids,
            session.call_activities, _presentation_facts(session),
        )


_PRESENTATION_METADATA = (
    "dialed_target", "connected_party", "connected_uri", "connected_display_name",
    "caller_name", "source_endpoint_id", "dest_endpoint_id", "target_endpoint_id",
    "endpoint_id", "session_device_id", "source_device_id", "target_device_id",
    "direction", "route_source", "video_requested", "video_receive_allowed",
    "video_send_enabled", "video_failure_reason", "conference_room", "announcement_id",
    "queue_id", "parking_slot", "event_only", "browser_early_media_tag",
)
_DESCRIPTOR_FACTS = (
    "endpoint_id", "endpoint_ids", "media_client_id", "local_bridge", "conference_room",
    "video_enabled", "video_requested", "video_failure_reason", "video_direction",
    "camera_send_authorized", "video_receive_allowed", "local_video_rtp_port",
    "early_media", "defer_audio_commit",
)


def _immutable(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (tuple, list, set, frozenset)):
        return tuple(_immutable(item) for item in value)
    return None


def _presentation_facts(session):
    """Fingerprint owned facts that change a view without changing call phase.

    A descriptor's identity participates so its pre-READY installation is a
    committed change. This stores no card cache and makes no lifecycle choice.
    """
    values = [(key, _immutable(session.metadata.get(key))) for key in _PRESENTATION_METADATA]
    for resource in session.resources:
        if resource.name.startswith(("softphone_media", "browser_connection:", "preanswered:")):
            value = resource.value
            data = (tuple((key, _immutable(value.get(key))) for key in _DESCRIPTOR_FACTS)
                    if isinstance(value, dict) else
                    tuple((key, _immutable(getattr(value, key, None))) for key in (
                        "video_requested", "video_enabled", "caller_video_send",
                        "caller_video_receive", "callee_video_send")))
            values.append((resource.name, (id(value), data)))
        if resource.name.startswith("relay:"):
            relay = resource.value
            video = getattr(relay, "video_relay", None)
            values.append((resource.name, (
                id(relay), getattr(relay, "video_failure_reason", ""),
                id(video) if video is not None else None,
                getattr(video, "started", False), getattr(video, "_stop_requested", False),
                str(getattr(getattr(video, "left", None), "video_format", "")),
                str(getattr(getattr(video, "right", None), "video_format", "")),
            )))
    for leg in session.legs.values():
        frames = leg.frame_transport
        if frames is not None:
            values.append((f"frames:{leg.leg_id}", (id(frames), frames.connection_generation,
                frames.media_generation, frames.closed)))
    return tuple(values)


@dataclass(frozen=True, slots=True)
class CallPrecondition:
    """One accepted operation refers to this owner and revision, not a UI event."""

    call_id: str
    generation: int
    owner: str
    sequence: int
    control: object

    @classmethod
    def capture(cls, session: "EndpointCallSession") -> "CallPrecondition":
        return cls(session.call_id, session.generation, session.owner,
                   session.event_context.sequence, session.control)

    def matches(self, session: "EndpointCallSession | None") -> bool:
        return bool(session is not None and session.live
                    and not session.absorbed_into_call_id
                    and session.call_id == self.call_id
                    and session.generation == self.generation
                    and session.control is self.control
                    and session.event_context.sequence == self.sequence)


def validate_call_snapshot(registry, call_id, *, expected_state="",
                           expected_sequence=0, precondition=None, endpoint_id=""):
    """Translate legacy event guards once, retaining strict operation ownership."""
    from .service_errors import service_error

    if registry.absorbed_into_call_id(call_id):
        raise service_error("The consultation was absorbed into another call",
                            "call_changed_during_operation", call_id=call_id)
    session = registry.control_session(call_id)
    context = registry.event_context(call_id)
    if precondition is not None and not precondition.matches(session):
        raise service_error("The call changed during the operation",
                            "call_changed_during_operation", call_id=call_id)
    actual = context.state if context is not None else "ended"
    if endpoint_id and session is not None:
        leg = session.legs.get(f"browser:{endpoint_id}")
        if leg is None:
            matching = [item for item in session.legs.values() if item.endpoint_id == endpoint_id]
            leg = matching[0] if len(matching) == 1 else None
        if leg is not None:
            actual = leg.state
        elif endpoint_id not in session.endpoint_claims:
            actual = "not_participant"
    expected = str(expected_state or "").strip().lower()
    # These are the two endpoint perspectives of the same unanswered phase.
    ringing = {"ringing", "remote_ringing"}
    if expected and actual != expected and not {actual, expected} <= ringing:
        raise service_error(f"call_id {call_id} is {actual}, expected {expected}",
                            "call_state_mismatch", call_id=call_id,
                            actual=actual, expected=expected)
    sequence = context.sequence if context is not None else 0
    if expected_sequence and sequence != int(expected_sequence):
        raise service_error(
            f"call_id {call_id} sequence is {sequence}, expected {expected_sequence}",
            "call_sequence_mismatch", call_id=call_id,
            actual=sequence, expected=expected_sequence,
        )
    return context
