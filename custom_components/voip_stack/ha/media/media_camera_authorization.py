# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Explicit camera consent for one browser owner of a live call.

A later OFF revokes pending grants immediately. Negotiated SDP capabilities
and compensating answers never grant permission to capture or send a camera.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Self

from ...drivers.ws.browser_media_descriptor import browser_media_descriptor
from ...drivers.sip import calls as sip_calls
from ...pbx.call.facts import CameraSendState
from ..runtime.entry import require_runtime_data

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from ...pbx.call.session import CallSession
    from ...pbx.runtime.registry import CallRegistry
    from ...drivers.sip.sip_client import SipCallClient


def _capture_owner(
    registry: CallRegistry, session: CallSession, endpoint_id: str,
) -> dict[str, object] | SipCallClient | None:
    descriptor = browser_media_descriptor(registry, session.call_id, endpoint_id)
    if descriptor is not None:
        return descriptor
    participants = session.participants
    if (participants.endpoint_id or participants.source_endpoint_id) != endpoint_id:
        return None
    return (sip_calls.sip_client_for(registry, session.call_id)
        or sip_calls.source_sip_client_for(registry, session.call_id))


@dataclass(slots=True)
class CameraSendAuthorization:
    hass: HomeAssistant
    session: CallSession
    endpoint_id: str
    state: CameraSendState
    requested: bool
    revocation: int
    previous: bool
    owns_target: Callable[[], bool] | None = None

    @property
    def current(self) -> bool:
        """Whether this exact consent has not been revoked or replaced."""
        return (
            self.session.camera_send_authorizations.get(self.endpoint_id) is self.state
            and self.state.revocations == self.revocation
            and (self.owns_target is None or self.owns_target())
        )

    def admitted(self) -> Self:
        self.previous = self.state.authorized
        return self

    def allowed(self, *, compensating: bool = False) -> bool:
        if not self.requested or not self.current:
            return False
        return self.previous if compensating else True

    def apply(self, *, compensating: bool = False, notify_worker: bool = True) -> bool:
        if (self.session.camera_send_authorizations.get(self.endpoint_id) is not self.state
                or self.owns_target is not None and not self.owns_target()):
            return False
        runtime = require_runtime_data(self.hass)
        registry, call_id = runtime.sip, self.session.call_id
        if (registry.get_session(call_id, generation=self.session.generation) is not self.session
                or not self.session.live):
            return False
        current_owner = _capture_owner(registry, self.session, self.endpoint_id)
        if current_owner is None or current_owner is not self.state.owner:
            return False
        self.state.authorized = self.allowed(compensating=compensating)
        if isinstance(current_owner, dict):
            current_owner["camera_send_authorized"] = self.state.authorized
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


def request_camera_send(
    hass: HomeAssistant, session: CallSession, endpoint_id: str, enabled: bool,
    *, owns_target: Callable[[], bool] | None = None,
) -> CameraSendAuthorization:
    runtime = require_runtime_data(hass)
    registry, call_id = runtime.sip, session.call_id
    if registry.get_session(call_id, generation=session.generation) is not session or not session.live:
        raise ValueError("The camera request belongs to an obsolete call")
    if type(enabled) is not bool:
        raise ValueError("Camera authorization must be boolean")
    owner = _capture_owner(registry, session, endpoint_id)
    state = session.camera_send_authorizations.get(endpoint_id)
    if state is None or state.owner is not owner:
        video = runtime.media.sessions_for("video").get((call_id, endpoint_id))
        if isinstance(owner, dict):
            previous = owner.get("camera_send_authorized") is True
        elif video is not None:
            previous = bool(video.camera_send_enabled)
        else:
            previous = False
        state = CameraSendState(owner, previous)
        session.camera_send_authorizations[endpoint_id] = state
    request = CameraSendAuthorization(hass, session, endpoint_id, state,
        enabled, state.revocations, state.authorized, owns_target)
    if not enabled:
        state.revocations += 1
        request.revocation = state.revocations
        request.apply()
        video = runtime.media.sessions_for("video").get((call_id, endpoint_id))
        if video is not None:
            video.camera_send_enabled = False
    return request
