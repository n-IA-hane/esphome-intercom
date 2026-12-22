# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Fingerprint HA descriptor/presentation facts without owning call mutation."""

from ...drivers.sip.dialog_observations import provisional_status
from ...drivers.ws.frame_ports import document_audio_port, document_video_port


def capture_call_view(session):
    """Capture host facts; accepted media already belongs to each LegSnapshot."""
    return (), presentation_facts(session)


_PRESENTATION_METADATA = (
    "dialed_target", "connected_party", "connected_uri", "connected_display_name",
    "caller_name", "session_device_id", "source_device_id", "target_device_id",
    "direction", "route_source", "video_requested", "video_receive_allowed",
    "video_send_enabled", "video_failure_reason", "conference_room", "announcement_id",
    "queue_id", "parking_slot",
)
_DESCRIPTOR_FACTS = (
    "endpoint_id", "endpoint_ids", "media_client_id", "local_bridge", "conference_room",
    "video_enabled", "video_requested", "video_failure_reason", "video_direction",
    "native_video_pending", "video_negotiated", "video_active",
    "camera_send_authorized", "video_receive_allowed", "local_video_rtp_port",
    "early_media", "defer_audio_commit",
)


def _immutable(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (tuple, list, set, frozenset)):
        return tuple(_immutable(item) for item in value)
    return None


def presentation_facts(session):
    """Fingerprint owned facts that change a view without changing call phase.

    A descriptor's identity participates so its pre-READY installation is a
    committed change. This stores no card cache and makes no lifecycle choice.
    """
    values = [(key, _immutable(session.metadata.get(key))) for key in _PRESENTATION_METADATA]
    values.extend((("observation_only", session.observation_only),
                   ("provisional_status", provisional_status(session)),
                   ("early_media", session.early_media_active)))
    for resource in session.resources:
        if resource.name.startswith("early_media:"):
            values.append((resource.name, resource.value.received_audio))
        if resource.name.startswith(("softphone_media", "preanswered:")):
            value = resource.value
            data = (tuple((key, _immutable(value.get(key))) for key in _DESCRIPTOR_FACTS)
                    if isinstance(value, dict) else
                    tuple((key, _immutable(getattr(value, key, None))) for key in (
                        "video_requested", "video_enabled", "caller_video_send",
                        "caller_video_receive", "callee_video_send")))
            relation = value.get("native_video") if isinstance(value, dict) else None
            relation_facts = (id(relation), relation.current) if relation is not None else None
            values.append((resource.name, (id(value), data, relation_facts)))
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
        frames = document_audio_port(leg)
        if frames is not None:
            values.append((f"frames:{leg.leg_id}", (id(frames), frames.connection_generation,
                frames.media_generation, frames.closed)))
        video_frames = document_video_port(leg)
        if video_frames is not None:
            attachment = video_frames.attachment
            values.append((f"video_frames:{leg.leg_id}", (
                id(video_frames), video_frames.connection_generation,
                video_frames.media_generation, video_frames.closed, video_frames.quiesced,
                id(attachment) if attachment is not None else None,
                attachment.current if attachment is not None else False,
            )))
    return tuple(values)
