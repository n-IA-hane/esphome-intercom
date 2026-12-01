"""Explicit camera consent for one browser owner of a live call.

A later OFF revokes pending grants immediately. Negotiated SDP capabilities
and compensating answers never grant permission to capture or send a camera.
"""

from dataclasses import dataclass

from .runtime_data import require_runtime_data
from .browser_media_descriptor import browser_media_descriptor


@dataclass(slots=True)
class CameraSendState:
    owner: object
    authorized: bool
    revocations: int = 0


@dataclass(slots=True)
class CameraSendAuthorization:
    hass: object
    session: object
    endpoint_id: str
    state: CameraSendState
    requested: bool
    revocation: int
    previous: bool

    def admitted(self):
        self.previous = self.state.authorized
        return self

    def allowed(self, *, compensating=False):
        if (not self.requested or self.state.revocations != self.revocation
                or self.session.camera_send_authorizations.get(self.endpoint_id) is not self.state):
            return False
        return self.previous if compensating else True

    def apply(self, *, compensating=False, notify_worker=True):
        if self.session.camera_send_authorizations.get(self.endpoint_id) is not self.state:
            return False
        runtime = require_runtime_data(self.hass)
        registry, call_id = runtime.sip, self.session.call_id
        descriptor = browser_media_descriptor(registry, call_id, self.endpoint_id)
        bound_endpoint = self.session.metadata.get("endpoint_id") or self.session.metadata.get("source_endpoint_id")
        client = ((registry.sip_client_for(call_id) or registry.source_sip_client_for(call_id))
            if bound_endpoint == self.endpoint_id else None)
        current_owner = descriptor if isinstance(descriptor, dict) else client
        if current_owner is not self.state.owner:
            return False
        self.state.authorized = self.allowed(compensating=compensating)
        if descriptor is self.state.owner and isinstance(descriptor, dict):
            descriptor["camera_send_authorized"] = self.state.authorized
        source = registry.resource_for(call_id, "browser_source")
        if (source is not None and getattr(source, "media", None) is self.state.owner
                and getattr(getattr(source, "call", None), "caller_endpoint_id", None) == self.endpoint_id):
            source.caller_video_send = self.state.authorized
        video = runtime.media.sessions_for("video").get((call_id, self.endpoint_id))
        if video is not None and video.camera_send_enabled != self.state.authorized:
            video.camera_send_enabled = self.state.authorized
            if notify_worker:
                video.media_generation += 1
                video.update_event.set()
        return self.state.authorized


def camera_send_authorized(session, endpoint_id, fallback, *, owner):
    state = session.camera_send_authorizations.get(endpoint_id) if session is not None else None
    return bool(state.authorized if state is not None and state.owner is owner else fallback)


def request_camera_send(hass, session, endpoint_id, enabled):
    runtime = require_runtime_data(hass)
    registry, call_id = runtime.sip, session.call_id
    descriptor = browser_media_descriptor(registry, call_id, endpoint_id)
    bound_endpoint = session.metadata.get("endpoint_id") or session.metadata.get("source_endpoint_id")
    client = ((registry.sip_client_for(call_id) or registry.source_sip_client_for(call_id))
        if bound_endpoint == endpoint_id else None)
    owner = descriptor if isinstance(descriptor, dict) else client
    state = session.camera_send_authorizations.get(endpoint_id)
    if state is None or state.owner is not owner:
        video = runtime.media.sessions_for("video").get((call_id, endpoint_id))
        if isinstance(descriptor, dict):
            previous = bool(descriptor.get("camera_send_authorized", False))
        elif video is not None:
            previous = bool(video.camera_send_enabled)
        else:
            previous = getattr(client, "video_direction", "inactive") in {"sendonly", "sendrecv"}
        state = CameraSendState(owner, previous)
        session.camera_send_authorizations[endpoint_id] = state
    request = CameraSendAuthorization(hass, session, endpoint_id, state,
        bool(enabled), state.revocations, state.authorized)
    if not enabled:
        state.revocations += 1
        request.revocation = state.revocations
        request.apply()
        video = runtime.media.sessions_for("video").get((call_id, endpoint_id))
        if video is not None:
            video.camera_send_enabled = False
    return request
